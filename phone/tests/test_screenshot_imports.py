"""End-to-end review, atomic partial publication, and screenshot retention."""

from datetime import UTC, date, datetime
from io import BytesIO
from unittest.mock import patch
from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models.deletion import RestrictedError
from django.http import Http404
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image

from cases.models import CaseMembership
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.import_checks import imported_sources
from core.analysis.retries import retry_analysis
from core.analysis.tests.test_openai_gateway import OPENAI
from core.analysis.tests.testing import external_grant_kwargs, retry_token
from core.analysis.worker import process_run
from core.case_search.indexing import add_sources
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.retention import set_evidence_archive
from core.evidence_chat.corpus import original_metadata
from core.models import (
    AnalysisRun,
    CaseAnalysisBatch,
    ChatSource,
    ChatTurn,
    EvidenceChat,
)
from core.parsers import read_source
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from image.models import ImageEvidence
from people.models import Person
from phone.analysis.screenshot_messages import OPERATION
from phone.grouping_models import ConversationPairRevision
from phone.message_groups import (
    remove_message_group_match,
    resolve_message_match,
)
from phone.models import (
    CommunicationContext,
    ConversationMessageGroup,
    ConversationMessageMembership,
    ScreenshotImportReview,
    ScreenshotMessageSource,
    TextMessageEvidence,
)
from phone.screenshot_imports import (
    ScreenshotDuplicates,
    get_review,
    publish_ready,
    save_group_match,
    save_review,
    start_import,
)
from phone.screenshot_matches import confirmation_proof

OVERLAP = "The longer message appears at the overlap."


def upload(name, size):
    content = BytesIO()
    Image.new("RGB", size, "white").save(content, format="PNG")
    return SimpleUploadedFile(name, content.getvalue(), content_type="image/png")


def bubble(text, *, side="left", y=0.2, partial=False):
    return {
        "text": text,
        "side": side,
        "region": [0.05, y, 0.85, y + 0.09],
        "partial": partial,
    }


def save_and_reopen(actor, case_id, run_id, revision, **changes):
    save_review(actor, case_id, run_id, revision, **changes)
    return get_review(actor, case_id, run_id)


@override_settings(PANDECT_AI_GATEWAY=OPENAI)
class ScreenshotImportTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.editor = self.users["editor"]
        self.owner = self.users["owner"]
        self.other = Person.objects.create(case=self.case, first_name="Second person")
        self.clock_source = self.text()
        external_grant_kwargs(self.case, OPERATION)

    def prepare(self, *recognitions, image_offset=0):
        files = [
            upload(f"chat-{index}.png", (120, 140 + index + image_offset))
            for index, _ in enumerate(recognitions)
        ]
        run = start_import(self.editor, self.case.pk, files, "imessage", uuid4())
        with patch(
            "core.analysis.gateway.GatewayClient.image_json",
            side_effect=[
                {"messages": rows, "partial": False, "group": False}
                for rows in recognitions
            ],
        ) as call:
            process_run(run.pk)
        self.assertEqual(call.call_count, len(recognitions))
        run.refresh_from_db()
        self.assertIn(run.status, ("complete", "partial"), run.error_code)
        return run

    def setup_review(self, run):
        draft = get_review(self.editor, self.case.pk, run.pk)
        return save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            draft["revision"],
            people={"left": str(self.person.pk), "right": str(self.other.pk)},
            order=[str(entry["image"].pk) for entry in draft["images"]],
        )

    def ready_single(self, body, *, image_offset):
        run = self.prepare([bubble(body)], image_offset=image_offset)
        review = self.setup_review(run)
        row = review["rows"][0]
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            rows={
                row["id"]: {"time_kind": "estimated_date", "time_value": "2026-11-12"}
            },
        )
        return run, review

    def compare_group_target(self, run, review, row, target):
        candidate = row["group_candidate"]
        resolved = resolve_message_match(
            self.case, candidate["sender"], candidate["recipient"], target.pk
        )
        self.assertIsNotNone(resolved)
        return confirmation_proof(run, review["revision"], candidate, resolved)

    def confirm_group_target(self, run, review, row, target):
        proof = self.compare_group_target(run, review, row, target)
        save_group_match(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            row["id"],
            target_id=target.pk,
            proof=proof,
        )
        return get_review(self.editor, self.case.pk, run.pk)

    def test_match_approval_is_atomic_audited_and_replay_preserves_later_removal(self):
        original, original_review = self.ready_single("Anchor", image_offset=43)
        publish_ready(
            self.editor, self.case.pk, original.pk, original_review["revision"]
        )
        anchor = TextMessageEvidence.objects.get(case=self.case)

        run, review = self.ready_single("Screenshot corroboration", image_offset=44)
        review = self.confirm_group_target(run, review, review["rows"][0], anchor)
        self.assertEqual(review["counts"]["ready"], 1)
        self.assertFalse(ConversationMessageGroup.objects.exists())
        revision = review["revision"]
        approved = [review["rows"][0]["approval"]]
        publish_ready(self.owner, self.case.pk, run.pk, revision, approved=approved)
        group = ConversationMessageGroup.objects.get(case=self.case)
        match = group.memberships.get(is_anchor_copy=False)
        self.assertEqual(group.anchor, anchor)
        self.assertEqual(match.matched_by, self.editor)
        self.assertLessEqual(match.matched_at, match.created_at)
        self.assertEqual(match.message.body, "Screenshot corroboration")
        self.assertEqual(match.message.screenshot_sources.count(), 1)
        pair = ConversationPairRevision.objects.get(case=self.case)
        source_revision, display_revision = pair.revision, pair.display_revision
        remove_message_group_match(self.editor, self.case.pk, match.message_id)
        publish_ready(self.owner, self.case.pk, run.pk, revision, approved=approved)
        pair.refresh_from_db()
        match.refresh_from_db()
        self.assertEqual(pair.revision, source_revision)
        self.assertNotEqual(pair.display_revision, display_revision)
        self.assertIsNotNone(match.removed_at)
        self.assertEqual(match.removed_by, self.editor)
        self.assertEqual(group.memberships.count(), 2)
        self.assertEqual(TextMessageEvidence.objects.filter(case=self.case).count(), 2)

    def test_matching_requires_fresh_confirmation_after_edit_or_target_archive(self):
        original, original_review = self.ready_single("Anchor", image_offset=43)
        publish_ready(
            self.editor, self.case.pk, original.pk, original_review["revision"]
        )
        anchor = TextMessageEvidence.objects.get(case=self.case)
        run, review = self.ready_single("Screenshot", image_offset=44)
        row_id = review["rows"][0]["id"]
        proof = self.compare_group_target(run, review, review["rows"][0], anchor)
        review = self.confirm_group_target(run, review, review["rows"][0], anchor)
        for body in ("Edited screenshot", "Screenshot"):
            review = save_and_reopen(
                self.editor,
                self.case.pk,
                run.pk,
                review["revision"],
                rows={row_id: {"text": body}},
            )
            self.assertEqual(review["counts"]["ready"], 0)
            self.assertIn("Review its match again", review["rows"][0]["reasons"][0])
        with self.assertRaisesMessage(ValidationError, "Reopen it before confirming"):
            save_group_match(
                self.editor,
                self.case.pk,
                run.pk,
                review["revision"],
                row_id,
                target_id=anchor.pk,
                proof=proof,
            )
        review = self.confirm_group_target(run, review, review["rows"][0], anchor)
        approved = [review["rows"][0]["approval"]]
        set_evidence_archive(
            self.editor, self.case.pk, "text-message", anchor.pk, archived=True
        )
        with self.assertRaisesMessage(ValidationError, "ready messages have changed"):
            publish_ready(
                self.editor,
                self.case.pk,
                run.pk,
                review["revision"],
                approved=approved,
            )
        self.assertEqual(TextMessageEvidence.objects.filter(case=self.case).count(), 1)
        self.assertFalse(ConversationMessageGroup.objects.exists())

    def test_conflicting_existing_targets_hold_a_resolved_screenshot_overlap(self):
        earlier = self.prepare(
            [bubble("First target"), bubble("Second target", y=0.5)],
            image_offset=43,
        )
        earlier_review = self.setup_review(earlier)
        estimate = {"time_kind": "estimated_date", "time_value": "2026-11-12"}
        earlier_review = save_and_reopen(
            self.editor,
            self.case.pk,
            earlier.pk,
            earlier_review["revision"],
            rows={row["id"]: estimate for row in earlier_review["rows"]},
        )
        publish_ready(self.editor, self.case.pk, earlier.pk, earlier_review["revision"])
        anchors = TextMessageEvidence.objects.filter(case=self.case).order_by("body")

        run = self.prepare([bubble(OVERLAP)], [bubble(OVERLAP)], image_offset=44)
        review = self.setup_review(run)
        (pair,) = review["suggestions"]
        first, second = review["rows"]
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            matches={pair["id"]: "separate"},
            rows={first["id"]: estimate, second["id"]: estimate},
        )
        for index, target in enumerate(anchors):
            review = self.confirm_group_target(
                run, review, review["rows"][index], target
            )
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            matches={pair["id"]: "match"},
            rows={second["id"]: {"time_kind": ""}},
        )
        self.assertEqual(review["counts"]["ready"], 0)
        self.assertIn("Choose one existing entry", review["rows"][0]["reasons"][0])
        review = self.confirm_group_target(run, review, review["rows"][0], anchors[0])
        self.assertEqual(review["counts"]["ready"], 1)
        publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        member = ConversationMessageMembership.objects.get(is_anchor_copy=False)
        self.assertEqual(member.group.anchor, anchors[0])
        self.assertEqual(member.message.screenshot_sources.count(), 2)

    def legacy_export_copies(self):
        copies = []
        for position in (1, 2):
            message = TextMessageEvidence.objects.create(
                id=UUID(int=position),
                case=self.case,
                uploaded_by=self.owner,
                sender=self.person,
                recipient=self.other,
                title="Retained export message",
                body="Two retained export copies",
                occurred_at=datetime(2026, 11, 12, 20, 14, tzinfo=UTC),
            )
            source = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Retained export {position}",
                file=ContentFile(b"Exported source", name=f"export-{position}.csv"),
            )
            CommunicationContext.objects.create(
                case=self.case,
                message=message,
                source_document=source,
                source_sha256=source.sha256,
                source_row=1,
                source_start=0,
                source_end=1,
                parser_version="synthetic-v1",
                timezone="UTC",
                raw_sender="Synthetic",
                native_message_id="source-message-copy",
            )
            copies.append(message)
        return copies

    def test_selecting_visible_export_entry_also_presents_exact_verified_copies(self):
        visible, hidden = self.legacy_export_copies()
        run, review = self.ready_single("Screenshot", image_offset=45)
        row = review["rows"][0]
        self.login("editor")
        path = reverse(
            "phone:screenshot_review",
            args=(self.case.pk, run.pk),
            query={"message": row["id"], "target": visible.pk},
        )
        response = self.client.get(path)
        self.assertContains(response, "Retained export copies in this match")
        self.assertContains(response, "Retained export 2")
        self.assertEqual(
            [copy.pk for copy in response.context["group_target"]["alternates"]],
            [hidden.pk],
        )
        review = self.confirm_group_target(run, review, row, visible)
        publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        group = ConversationMessageGroup.objects.get(case=self.case)
        self.assertCountEqual(
            group.memberships.filter(is_anchor_copy=True).values_list(
                "message_id", flat=True
            ),
            [visible.pk, hidden.pk],
        )

    def test_native_match_review_confirms_exact_legacy_export_copies(self):
        visible, hidden = self.legacy_export_copies()
        run, review = self.ready_single(
            "Screenshot of exported message", image_offset=45
        )
        row_id = review["rows"][0]["id"]
        self.assertIsNone(
            resolve_message_match(self.case, self.other.pk, self.person.pk, hidden.pk)
        )
        self.login("editor")
        path = reverse("phone:screenshot_review", args=(self.case.pk, run.pk))
        comparison = reverse(
            "phone:screenshot_review",
            args=(self.case.pk, run.pk),
            query={"message": row_id, "target": hidden.pk},
        )
        response = self.client.get(comparison)
        self.assertContains(response, "Entry shown in Conversations")
        self.assertContains(
            response,
            f'href="{
                reverse(
                    "core:evidence:detail",
                    args=(self.case.pk, "text-message", hidden.pk),
                )
            }"',
        )
        self.assertEqual(response.context["group_target"]["anchor"].pk, visible.pk)
        self.assertRedirects(
            self.client.post(
                comparison,
                response.context["forms"]["group_match"].initial
                | {"action": "group_match"},
            ),
            path,
        )
        review = get_review(self.editor, self.case.pk, run.pk)
        publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        group = ConversationMessageGroup.objects.get(case=self.case)
        self.assertEqual(group.anchor, visible)
        self.assertCountEqual(
            group.memberships.filter(is_anchor_copy=True).values_list(
                "message_id", flat=True
            ),
            [visible.pk, hidden.pk],
        )
        set_evidence_archive(
            self.editor,
            self.case.pk,
            "text-message",
            visible.pk,
            archived=True,
        )
        target = resolve_message_match(
            self.case, self.person.pk, self.other.pk, hidden.pk
        )
        self.assertEqual(target["anchor"].pk, hidden.pk)
        self.assertEqual(target["data"]["group"], str(group.pk))
        set_evidence_archive(
            self.editor,
            self.case.pk,
            "text-message",
            visible.pk,
            archived=False,
        )
        target = resolve_message_match(
            self.case, self.person.pk, self.other.pk, hidden.pk
        )
        self.assertEqual(target["anchor"].pk, visible.pk)

    def test_batch_overlap_and_held_rows_are_saved_atomically_and_replay_safe(self):
        run = self.prepare(
            [bubble(OVERLAP)],
            [bubble(OVERLAP), bubble("Follow-up", side="right", y=0.55, partial=True)],
        )
        review = self.setup_review(run)
        self.assertEqual(review["counts"]["held"], 3)
        (suggestion,) = review["suggestions"]
        first, duplicate, held = review["rows"]
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            matches={suggestion["id"]: "match"},
            rows={
                first["id"]: {"time_kind": "estimated_date", "time_value": "2026-11-12"}
            },
        )
        revision = review["revision"]
        self.assertEqual(
            review["counts"],
            {
                "ready": 1,
                "held": 1,
                "excluded": 0,
                "published": 0,
                "matched": 1,
            },
        )
        self.assertFalse(TextMessageEvidence.objects.filter(case=self.case).exists())
        publish_ready(self.editor, self.case.pk, run.pk, revision)
        review = get_review(self.editor, self.case.pk, run.pk)
        saved = TextMessageEvidence.objects.get(case=self.case)
        self.assertEqual(saved.sender, self.person)
        self.assertEqual(saved.recipient, self.other)
        self.assertIsNone(saved.occurred_at)
        self.assertEqual(saved.screenshot_context.estimated_date, date(2026, 11, 12))
        self.assertEqual(saved.screenshot_context.time_set_by, self.editor)
        self.assertEqual(
            list(saved.screenshot_sources.values_list("image_id", flat=True)),
            [first["image"].pk, duplicate["image"].pk],
        )
        self.assertEqual(review["counts"]["held"], 1)
        self.assertEqual(
            publish_ready(self.editor, self.case.pk, run.pk, revision),
            review["revision"],
        )
        with self.assertRaisesMessage(ValidationError, "review has changed"):
            save_review(self.editor, self.case.pk, run.pk, revision, rows={})
        draft = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            rows={
                held["id"]: {
                    "text": "Verified follow-up",
                    "text_confirmed": True,
                    "time_kind": "evidence",
                    "time_value": "2026-11-12T16:20",
                    "time_zone": "America/Toronto",
                    "time_source_kind": "text",
                    "time_source_id": str(self.clock_source.pk),
                }
            },
        )
        publish_ready(self.editor, self.case.pk, run.pk, draft["revision"])
        done = get_review(self.editor, self.case.pk, run.pk)
        self.assertEqual(done["counts"]["published"], 2)
        self.assertEqual(
            publish_ready(self.editor, self.case.pk, run.pk, revision), done["revision"]
        )
        self.assertEqual(done["rows"][-1]["text"], "Verified follow-up")
        followup = TextMessageEvidence.objects.get(case=self.case, sender=self.other)
        self.assertEqual(
            followup.occurred_at, datetime(2026, 11, 12, 21, 20, tzinfo=UTC)
        )
        self.assertEqual(
            followup.screenshot_context.time_source_id, self.clock_source.pk
        )
        self.assertEqual(followup.screenshot_sources.get().raw_text, "Follow-up")

        batches = list(CaseAnalysisBatch.objects.filter(scope__type="messages"))
        self.assertEqual(len(batches), 2)
        sources = [
            list(imported_sources(self.case, batch.scope)[1]) for batch in batches
        ]
        self.assertCountEqual(sources, [[saved], [followup]])
        for batch in batches:
            for _ in range(5):
                if (status := prepare_case_analysis_batch(batch.pk)) != "queued":
                    break
            self.assertEqual(status, "complete")

    def test_disagreeing_manual_overlap_keeps_one_explicit_clock(self):
        run = self.prepare(
            [bubble("blurr", side="unknown", partial=True)],
            [bubble("Yes")],
        )
        review = self.setup_review(run)
        first, second = review["rows"]
        self.assertFalse(review["suggestions"])
        key = f"{first['id']}|{second['id']}"
        estimate = {"time_kind": "estimated_date", "time_value": "2026-11-12"}
        evidence = {
            "time_kind": "evidence",
            "time_value": "2026-11-12T14:00",
            "time_zone": "UTC",
            "time_source_kind": "text",
            "time_source_id": str(self.clock_source.pk),
        }
        review = save_and_reopen(
            self.owner,
            self.case.pk,
            run.pk,
            review["revision"],
            matches={key: "match"},
            rows={
                first["id"]: estimate
                | {"text": "Yes", "side": "left", "text_confirmed": True},
                second["id"]: evidence,
            },
        )
        self.assertEqual(review["counts"]["held"], 2)
        self.assertIn(
            "Choose the sent-time source", " ".join(review["rows"][0]["reasons"])
        )
        with self.assertRaisesMessage(ValidationError, "no ready messages"):
            publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            rows={first["id"]: {"time_kind": ""}},
        )
        self.assertEqual(review["counts"]["ready"], 1)
        publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        message = TextMessageEvidence.objects.get(case=self.case)
        self.assertEqual(message.body, "Yes")
        self.assertEqual(
            message.screenshot_context.time_source_id, self.clock_source.pk
        )
        self.assertEqual(message.screenshot_context.time_set_by, self.owner)
        self.assertCountEqual(
            message.screenshot_sources.values_list("raw_text", flat=True),
            ["blurr", "Yes"],
        )

    def test_retry_recovers_unpublished_image_and_cannot_republish_owned_rows(self):
        prior = self.prepare(
            [bubble("Original"), bubble("Held", y=0.6, partial=True)], []
        )
        initial = self.setup_review(prior)
        estimate = {"time_kind": "estimated_date", "time_value": "2026-11-12"}
        initial = save_and_reopen(
            self.editor,
            self.case.pk,
            prior.pk,
            initial["revision"],
            rows={initial["rows"][0]["id"]: estimate},
        )
        # Another attempt was already prepared before the original approval.
        later, created, issue = retry_analysis(
            self.owner,
            self.case.pk,
            prior.pk,
            route_token=retry_token(self.case, self.owner, prior),
        )
        self.assertTrue(created, issue)
        with patch(
            "core.analysis.gateway.GatewayClient.image_json",
            side_effect=[
                {
                    "messages": [bubble("Held"), bubble("Changed reading", y=0.6)],
                    "group": False,
                    "partial": False,
                },
                {"messages": [bubble("Recovered")], "group": False, "partial": False},
            ],
        ):
            process_run(later.pk)
        newer = self.setup_review(later)
        newer = save_and_reopen(
            self.owner,
            self.case.pk,
            later.pk,
            newer["revision"],
            rows={row["id"]: estimate for row in newer["rows"]},
        )
        publish_ready(self.editor, self.case.pk, prior.pk, initial["revision"])
        with self.assertRaisesMessage(ValidationError, "ready messages have changed"):
            publish_ready(
                self.owner, self.case.pk, later.pk, newer["revision"], review=newer
            )
        newer = get_review(self.owner, self.case.pk, later.pk)
        self.assertEqual([row["text"] for row in newer["rows"]], ["Recovered"])
        self.assertEqual(newer["images"][0]["published_review"], prior.pk)
        publish_ready(self.owner, self.case.pk, later.pk, newer["revision"])
        original = get_review(self.owner, self.case.pk, prior.pk)
        self.assertEqual(original["counts"]["held"], 1)
        self.assertEqual(original["images"][1]["published_review"], later.pk)
        reused, created, issue = retry_analysis(self.owner, self.case.pk, prior.pk)
        self.assertFalse(created, issue)
        self.assertEqual(reused.pk, prior.pk)
        self.assertCountEqual(
            TextMessageEvidence.objects.filter(case=self.case).values_list(
                "body", flat=True
            ),
            ["Original", "Recovered"],
        )

    def test_retry_sends_only_images_without_published_messages(self):
        prior = self.prepare([bubble("Original")], [])
        review = self.setup_review(prior)
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            prior.pk,
            review["revision"],
            rows={
                review["rows"][0]["id"]: {
                    "time_kind": "estimated_date",
                    "time_value": "2026-11-12",
                }
            },
        )
        retry, created, issue = retry_analysis(
            self.owner,
            self.case.pk,
            prior.pk,
            route_token=retry_token(self.case, self.owner, prior),
        )
        self.assertTrue(created, issue)
        publish_ready(self.editor, self.case.pk, prior.pk, review["revision"])
        with patch(
            "core.analysis.gateway.GatewayClient.image_json",
            return_value={
                "messages": [bubble("Recovered")],
                "group": False,
                "partial": False,
            },
        ) as vision:
            process_run(retry.pk)
        vision.assert_called_once()
        retry.refresh_from_db()
        self.assertEqual(retry.status, "complete", retry.error_code)
        reopened = get_review(self.owner, self.case.pk, retry.pk)
        self.assertEqual(reopened["images"][0]["published_review"], prior.pk)
        self.assertEqual([row["text"] for row in reopened["rows"]], ["Recovered"])

    def test_reusing_retained_image_preserves_its_published_and_held_rows(self):
        prior = self.prepare([bubble("Saved"), bubble("Held", y=0.6, partial=True)])
        draft = self.setup_review(prior)
        estimate = {"time_kind": "estimated_date", "time_value": "2026-11-12"}
        draft = save_and_reopen(
            self.owner,
            self.case.pk,
            prior.pk,
            draft["revision"],
            rows={draft["rows"][0]["id"]: estimate},
        )
        publish_ready(self.owner, self.case.pk, prior.pk, draft["revision"])
        snapshot = prior.inputs[0]
        run = start_import(
            self.editor,
            self.case.pk,
            [upload("retained-again.png", (120, 140)), upload("new.png", (124, 144))],
            "imessage",
            uuid4(),
            decisions={snapshot["sha256"]: (snapshot["evidence_id"], "")},
        )
        self.assertIsNone(run.previous_run_id)
        metadata = AnalysisRun.objects.get(
            case=self.case,
            operation="image_metadata",
            inputs__contains=[{"evidence_id": run.inputs[1]["evidence_id"]}],
        )
        self.assertEqual(
            [entry["evidence_id"] for entry in metadata.inputs],
            [run.inputs[1]["evidence_id"]],
        )
        with patch(
            "core.analysis.gateway.GatewayClient.image_json",
            return_value={
                "messages": [bubble("New material")],
                "group": False,
                "partial": False,
            },
        ) as vision:
            process_run(run.pk)
        vision.assert_called_once()
        draft = self.setup_review(run)
        self.assertEqual(draft["images"][0]["published_review"], prior.pk)
        self.assertEqual([row["text"] for row in draft["rows"]], ["New material"])
        draft = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            draft["revision"],
            rows={draft["rows"][0]["id"]: estimate},
        )
        publish_ready(self.editor, self.case.pk, run.pk, draft["revision"])
        self.assertEqual(
            get_review(self.owner, self.case.pk, prior.pk)["counts"]["held"], 1
        )
        self.assertCountEqual(
            TextMessageEvidence.objects.filter(case=self.case).values_list(
                "body", flat=True
            ),
            ["Saved", "New material"],
        )
        self.login("editor")
        processing_url = reverse("core:analysis:processing", args=[self.case.pk])
        processing = self.client.get(processing_url)
        self.assertIn(
            prior.pk, [run.pk for run in processing.context["message_reviews"]]
        )
        ScreenshotImportReview.objects.filter(run=prior).delete()
        review = get_review(self.owner, self.case.pk, run.pk)
        self.assertTrue(review["images"][0]["published_elsewhere"])
        self.assertIsNone(review["images"][0]["published_review"])
        self.assertFalse(get_review(self.owner, self.case.pk, prior.pk)["rows"])
        self.assertEqual([row["text"] for row in review["rows"]], ["New material"])
        processing = self.client.get(processing_url)
        self.assertNotIn(
            prior.pk, [run.pk for run in processing.context["message_reviews"]]
        )

    def test_cross_case_and_revoked_access_are_checked_before_publication(self):
        run = self.prepare([bubble("Recorded message")])
        review = self.setup_review(run)
        key = review["rows"][0]["id"]
        outsider_evidence = self.text()
        other_source = type(outsider_evidence).objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Other clock",
            body="Other case material",
        )
        with self.assertRaisesMessage(ValidationError, "active supporting evidence"):
            save_review(
                self.editor,
                self.case.pk,
                run.pk,
                review["revision"],
                rows={
                    key: {
                        "time_kind": "evidence",
                        "time_value": "2026-11-12T16:20",
                        "time_zone": "America/Toronto",
                        "time_source_kind": "text",
                        "time_source_id": str(other_source.pk),
                    }
                },
            )
        self.assertEqual(
            get_review(self.owner, self.case.pk, run.pk)["revision"], review["revision"]
        )
        with self.assertRaises(PermissionDenied):
            get_review(self.users["viewer"], self.case.pk, run.pk)
        with self.assertRaises(Http404):
            get_review(self.users["outsider"], self.case.pk, run.pk)
        CaseMembership.objects.filter(case=self.case, user=self.editor).delete()
        with self.assertRaises(Http404):
            publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        self.assertFalse(TextMessageEvidence.objects.filter(case=self.case).exists())

    def test_overlap_suggestions_can_use_complete_bubbles_beside_cropped_edges(self):
        run = self.prepare(
            [bubble(OVERLAP), bubble("Clipped next message", y=0.55, partial=True)],
            [bubble("Clipped earlier message", partial=True), bubble(OVERLAP, y=0.55)],
        )
        review = self.setup_review(run)
        (suggestion,) = review["suggestions"]
        self.assertEqual(suggestion["first"]["text"], OVERLAP)
        self.assertEqual(suggestion["second"]["text"], OVERLAP)
        self.assertEqual(review["counts"]["held"], 4)

    def test_batch_writes_and_search_indexing_follow_prelock_checksum(self):
        run = self.prepare(
            [bubble(f"Message {index}", y=0.05 + index / 12) for index in range(9)]
        )
        review = self.setup_review(run)
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            rows={
                row["id"]: {"time_kind": "estimated_date", "time_value": "2026-11-12"}
                for row in review["rows"]
            },
        )

        def verified_read(source, *, maximum):
            self.assertFalse(
                any("FOR UPDATE" in query["sql"] for query in queries.captured_queries)
            )
            return read_source(source, maximum=maximum)

        with (
            CaptureQueriesContext(connection) as queries,
            patch(
                "phone.screenshot_imports.read_source", side_effect=verified_read
            ) as read,
            patch("phone.screenshot_imports.add_sources", wraps=add_sources) as index,
        ):
            publish_ready(
                self.editor, self.case.pk, run.pk, review["revision"], review=review
            )
        read.assert_called_once()
        index.assert_called_once()
        saved = TextMessageEvidence.objects.filter(case=self.case)
        self.assertCountEqual(
            index.call_args.args[2], saved.values_list("pk", flat=True)
        )
        self.assertEqual(saved.count(), 9)
        for table in (
            "textmessageevidence",
            "screenshotmessagecontext",
            "screenshotmessagesource",
        ):
            self.assertEqual(
                sum(
                    query["sql"].startswith(f'INSERT INTO "phone_{table}"')
                    for query in queries
                ),
                1,
            )

    def test_conflicting_manual_matches_roll_back_before_reopening(self):
        run = self.prepare(
            [bubble("First"), bubble("Second", y=0.6)], [bubble("Adjacent")]
        )
        review = self.setup_review(run)
        first, second, adjacent = review["rows"]
        first_pair = f"{first['id']}|{adjacent['id']}"
        second_pair = f"{second['id']}|{adjacent['id']}"
        revision = save_review(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            matches={first_pair: "match"},
        )
        with self.assertRaisesMessage(
            ValidationError, "one region from each screenshot"
        ):
            save_review(
                self.editor,
                self.case.pk,
                run.pk,
                revision,
                matches={second_pair: "match"},
            )
        revision = save_review(
            self.editor,
            self.case.pk,
            run.pk,
            revision,
            rows={first["id"]: {"excluded": True}},
            matches={second_pair: "match"},
        )
        with self.assertRaisesMessage(
            ValidationError, "one region from each screenshot"
        ):
            save_review(
                self.editor,
                self.case.pk,
                run.pk,
                revision,
                rows={first["id"]: {"excluded": False}},
            )
        restored = get_review(self.editor, self.case.pk, run.pk)
        self.assertEqual(restored["revision"], revision)
        self.assertEqual(restored["rows"][0]["state"], "excluded")

    def test_late_unresolved_duplicate_requires_no_original_storage_writes(self):
        prior = self.prepare([bubble("Existing")])
        existing = ImageEvidence.objects.get(pk=prior.inputs[0]["evidence_id"])
        key = uuid4()

        def submit(**kwargs):
            return start_import(
                self.editor,
                self.case.pk,
                [upload("new.png", (160, 160)), upload("existing.png", (120, 140))],
                "imessage",
                key,
                **kwargs,
            )

        storage = existing.file.storage
        with patch.object(storage, "save", wraps=storage.save) as write:
            with self.assertRaises(ScreenshotDuplicates):
                submit()
            write.assert_not_called()
            run = submit(decisions={existing.sha256: (str(existing.pk), "")})
            write.assert_called_once()
        new = ImageEvidence.objects.get(case=self.case, title="new.png")
        self.assertEqual(
            [entry["evidence_id"] for entry in run.inputs],
            [str(new.pk), str(existing.pk)],
        )

    def test_source_integrity_failure_cannot_partially_publish_a_batch(self):
        run = self.prepare([bubble("First message")], [bubble("Second message")])
        review = self.setup_review(run)
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            rows={
                row["id"]: {"time_kind": "estimated_date", "time_value": "2026-11-12"}
                for row in review["rows"]
            },
        )
        first, second = (record["image"] for record in review["images"])
        second.file.storage.delete(second.file.name)
        with self.assertRaisesMessage(AnalysisError, "source_unavailable"):
            publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        self.assertFalse(TextMessageEvidence.objects.filter(case=self.case).exists())
        self.assertTrue(first.file.storage.exists(first.file.name))

    def test_publication_verifies_the_separate_file_cited_for_recorded_time(self):
        run = self.prepare([bubble("Recorded message")])
        clock = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic clock reference",
            file=ContentFile(b"Recorded at 16:20", name="clock.txt"),
        )
        review = self.setup_review(run)
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            rows={
                review["rows"][0]["id"]: {
                    "time_kind": "evidence",
                    "time_value": "2026-11-12T16:20",
                    "time_zone": "America/Toronto",
                    "time_source_kind": "document",
                    "time_source_id": str(clock.pk),
                }
            },
        )
        with clock.file.storage.open(clock.file.name, "wb") as stream:
            stream.write(b"Recorded at 16:30")
        with self.assertRaisesMessage(AnalysisError, "source_changed"):
            publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        clock.file.storage.delete(clock.file.name)
        with self.assertRaisesMessage(AnalysisError, "source_unavailable"):
            publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        self.assertFalse(TextMessageEvidence.objects.filter(case=self.case).exists())
        clock.file.storage.save(clock.file.name, ContentFile(b"Recorded at 16:20"))
        publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        saved = TextMessageEvidence.objects.get(case=self.case)
        self.assertEqual(saved.occurred_at, datetime(2026, 11, 12, 21, 20, tzinfo=UTC))

    def test_approval_bounds_total_additional_clock_files_before_reading(self):
        run = self.prepare([bubble("First"), bubble("Second", y=0.6)])
        review = self.setup_review(run)
        clocks = {}
        for index, row in enumerate(review["rows"]):
            clock = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Synthetic time reference {index}",
                file=ContentFile(bytes([65 + index]) * 64, name=f"clock-{index}.txt"),
            )
            clocks[row["id"]] = {
                "time_kind": "evidence",
                "time_value": "2026-11-12T16:20",
                "time_zone": "UTC",
                "time_source_kind": "document",
                "time_source_id": str(clock.pk),
            }
        review = save_and_reopen(
            self.editor, self.case.pk, run.pk, review["revision"], rows=clocks
        )
        self.assertEqual(review["counts"]["ready"], 2)
        with (
            self.settings(PANDECT_MAX_FILE_BYTES=100),
            patch("phone.screenshot_imports.storage_identity") as identify,
            self.assertRaisesMessage(ValidationError, "too large to verify together"),
        ):
            publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        identify.assert_not_called()
        self.assertFalse(TextMessageEvidence.objects.filter(case=self.case).exists())

    def test_retained_links_survive_one_image_deletion_and_remove_last_derivation(self):
        run = self.prepare([bubble(OVERLAP)], [bubble(OVERLAP)])
        review = self.setup_review(run)
        first, second = review["rows"]
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            matches={review["suggestions"][0]["id"]: "match"},
            rows={
                first["id"]: {"time_kind": "estimated_date", "time_value": "2026-11-12"}
            },
        )
        publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        saved = TextMessageEvidence.objects.get(case=self.case)
        self.owner.is_superuser = True
        chat = EvidenceChat.objects.create(case=self.case, created_by=self.owner)
        turns = [
            ChatTurn.objects.create(
                case=self.case,
                chat=chat,
                asked_by=self.owner,
                question="Review timing",
                status=ChatTurn.Status.COMPLETE,
                ordinal=ordinal,
                submission_id=uuid4(),
            )
            for ordinal in (1, 2)
        ]
        _, _, dependencies = original_metadata(saved, "text-message")
        citation = ChatSource.objects.create(
            case=self.case,
            turn=turns[0],
            locator={"dependencies": dependencies},
            evidence_kind="text-message",
            evidence_id=saved.pk,
            key=str(saved.pk),
            record_key=str(saved.pk),
        )
        plan = plan_deletion(first["image"], "image")
        self.assertFalse(plan.blocker)
        reviewed = {entry["id"] for entry in plan.entries}
        self.assertTrue({str(o.pk) for o in (chat, citation, *turns)} <= reviewed)
        execute_deletion(plan, self.owner)
        self.assertFalse(ChatTurn.objects.filter(chat_id=chat.pk).exists())
        self.assertTrue(TextMessageEvidence.objects.filter(pk=saved.pk).exists())
        self.assertFalse(AnalysisRun.objects.filter(pk=run.pk).exists())
        self.assertEqual(
            ScreenshotMessageSource.objects.get(message=saved).image_id,
            second["image"].pk,
        )
        batch = CaseAnalysisBatch.objects.get(case=self.case, scope__type="messages")
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "queued")
        batch.refresh_from_db()
        self.assertEqual(batch.processed_sources, 1)
        self.assertEqual(batch.error_code, "")
        with self.assertRaises(RestrictedError):
            second["image"].delete()
        metadata, _, dependencies = original_metadata(saved, "text-message")
        self.assertIn("iMessage", metadata)
        self.assertIn(str(second["image"].pk), str(dependencies))
        plan = plan_deletion(second["image"], "image")
        self.assertFalse(plan.blocker)
        execute_deletion(plan, self.owner)
        self.assertFalse(TextMessageEvidence.objects.filter(pk=saved.pk).exists())

    def test_upload_replays_retain_one_original_per_position(self):
        key = uuid4()

        def launch():
            return start_import(
                self.editor,
                self.case.pk,
                [upload("first.png", (120, 140)), upload("second.png", (120, 150))],
                "whatsapp",
                key,
            )

        self.assertEqual(launch().pk, launch().pk)
        self.assertEqual(ImageEvidence.objects.filter(case=self.case).count(), 2)

    def test_case_deletion_collects_screenshot_messages_and_regions_together(self):
        run = self.prepare([bubble("One message")])
        review = self.setup_review(run)
        review = save_and_reopen(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            rows={
                review["rows"][0]["id"]: {
                    "time_kind": "estimated_date",
                    "time_value": "2026-11-12",
                }
            },
        )
        publish_ready(self.editor, self.case.pk, run.pk, review["revision"])
        self.case.delete()
        self.assertFalse(ScreenshotMessageSource.objects.exists())
        self.assertFalse(TextMessageEvidence.objects.exists())
