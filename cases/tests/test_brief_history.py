"""Synthetic issue times and event times deliberately disagree."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.briefs import BriefExhibitForm
from cases.models import BriefRevision, CaseMembership
from core.analysis.services import start_run
from core.analysis.tests.testing import preview_image_bytes
from core.analysis.worker import process_run
from core.evidence.packet import packet_sources
from core.models import AnalysisRun
from core.storage import verify_file_contents
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from image.models import ImageEvidence
from phone.models import TextMessageEvidence
from text.models import TextEvidence, WrittenAttribution

ISSUED = datetime(2026, 3, 12, 20, 0, 0, 123456, tzinfo=UTC)
LATER = ISSUED + timedelta(days=1)


def _added(row, when):
    type(row).objects.filter(pk=row.pk).update(created_at=when, edited_at=when)
    row.refresh_from_db()
    return row


def _exhibit(row, title, excerpt, *, role="support", quote=False):
    kind = {
        TextEvidence: "text",
        DocumentEvidence: "document",
        ImageEvidence: "image",
        TextMessageEvidence: "text-message",
    }[type(row)]
    ref = f"{kind}:{row.pk}"
    (source,) = packet_sources(row.case, {ref: ""}, active_only=True)
    form = BriefExhibitForm(
        {
            "title": title,
            "kind": role,
            "date": "2026-03-12",
            "citation": "Gate file · " + title,
            "excerpt": excerpt,
            "wording": "quote" if quote else "paraphrase",
        },
        source=source,
    )
    if not form.check_wording(row.case, source):
        raise ValueError(form.errors)
    return form.snapshot(
        ref, source["version"], form.quotation["digest"] if quote else ""
    )


def _issued(case, reviewer, when, exhibits, interpretation, previous=None):
    review = BriefRevision.objects.create(
        case=case,
        author=case.owner,
        title="Gate handover",
        number=previous.number + 1 if previous else 1,
        cutoff=ISSUED.date(),
        conclusion=interpretation,
        questions="Who was present?",
        exhibits=exhibits,
        reviewed_at=when,
        reviewed_by=reviewer,
        **({"brief_id": previous.brief_id} if previous else {}),
    )
    BriefRevision.objects.filter(pk=review.pk).update(
        created_at=when - timedelta(minutes=1)
    )
    review.refresh_from_db()
    return review


def gate_reviews(case, reviewer):
    type(case).objects.filter(pk=case.pk).update(created_at=ISSUED - timedelta(days=1))
    case.refresh_from_db()
    common = {"case": case, "uploaded_by": case.owner}
    gate = _added(
        ImageEvidence.objects.create(
            **common,
            title="Camera file",
            file=ContentFile(preview_image_bytes(), name="gate.png"),
        ),
        ISSUED - timedelta(hours=1),
    )
    roster = _added(
        TextEvidence.objects.create(
            **common,
            title="Roster original",
            body="Night shift\nHandover at 18:00.\nSigned.",
        ),
        ISSUED - timedelta(hours=1),
    )
    log = _added(
        DocumentEvidence.objects.create(
            **common,
            title="Late delivery",
            collected_at=ISSUED - timedelta(hours=2),
            file=ContentFile(
                b"12 March. Actual handover at 18:10.", name="handover.txt"
            ),
        ),
        LATER - timedelta(hours=2),
    )
    gate_entry = _exhibit(
        gate, "Gate image", "Camera shows 17:56. Adding seven minutes gives 18:03."
    )
    roster_entry = _exhibit(roster, "Posted roster", "Handover at 18:00.", quote=True)
    earlier = _issued(
        case,
        reviewer,
        ISSUED,
        [gate_entry, roster_entry],
        "18:03 is after the roster handover at 18:00.",
    )
    later = _issued(
        case,
        case.owner,
        LATER,
        [
            gate_entry,
            roster_entry | {"kind": "contrary"},
            _exhibit(
                log, "Handover log", "The log places handover at 18:10 on 12 March."
            ),
        ],
        "18:03 is before the logged handover at 18:10, despite the 18:00 roster.",
        earlier,
    )
    return earlier, later, gate, roster, log


@override_settings(PANDECT_AIRGAP=True)
class ReviewHistoryTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("viewer")
        self.first, self.second, self.gate, self.roster, self.log = gate_reviews(
            self.case, self.users["editor"]
        )
        self.history = reverse(
            "cases:brief_history", args=[self.case.pk, self.first.pk]
        )
        self.compare = self.history + "?compare=now"

    def test_review_excludes_even_the_existence_of_later_work_and_drafts(self):
        draft = _issued(
            self.case,
            self.case.owner,
            LATER + timedelta(hours=1),
            self.second.exhibits,
            "Unissued draft",
            self.second,
        )
        BriefRevision.objects.filter(pk=draft.pk).update(
            reviewed_by=None, reviewed_at=None
        )
        with patch(
            "cases.briefs.verify_file_contents", wraps=verify_file_contents
        ) as verify:
            earlier = self.client.get(
                self.history, {"cutoff": "2030-01-01", "latest": "on"}
            )
            self.assertEqual(
                [call.args[0].pk for call in verify.call_args_list], [self.gate.pk]
            )
        for text in (
            "Available by",
            "12 Mar 2026, 20:00:00.123456 UTC",
            "Reviewed by editor",
            "17:56",
            "18:03",
            "18:00",
            self.first.conclusion,
            self.first.exhibits[0]["version"],
        ):
            self.assertContains(earlier, text)
        for later in (
            "Late delivery",
            "Handover log",
            "18:10",
            str(self.log.pk)[:8],
            "13 Mar",
            self.second.conclusion,
            "Revision 2",
            "Unissued draft",
            "data-suggestions-url",
            "case-activity-versions",
        ):
            self.assertNotContains(earlier, later)
        self.assertIn("no-store", earlier["Cache-Control"])
        self.assertEqual(
            self.client.get(
                reverse("cases:brief_history", args=[self.case.pk, draft.pk])
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(self.history, {"action": "issue"}).status_code, 405
        )
        activity = self.client.get(
            reverse("cases:activity", args=[self.case.pk]), {"access": 1}
        )
        self.assertEqual(activity.json(), {"role": "viewer", "versions": {}})

    def test_compare_is_stable_read_only_and_separates_new_evidence_from_new_citations(
        self,
    ):
        extra = _added(self.text(), ISSUED - timedelta(minutes=10))
        self.second.exhibits.append(
            _exhibit(extra, "Earlier record", "An earlier entry.")
        )
        BriefRevision.objects.filter(pk=self.second.pk).update(
            exhibits=self.second.exhibits
        )
        previous = list(BriefRevision.objects.values().order_by("number"))
        with (
            patch("core.analysis.gateway._exchange") as gateway,
            patch("core.case_search.discovery.related_sources") as search,
        ):
            page = self.client.get(self.compare)
            again = self.client.get(self.compare)
        gateway.assert_not_called()
        search.assert_not_called()
        self.assertEqual(page.content, again.content)
        self.assertEqual(
            previous, list(BriefRevision.objects.values().order_by("number"))
        )
        for text in (
            "Still supported by the same version",
            "Changed citation",
            "Contrary material",
            "New citation",
            "Already in the case",
            "Added after review",
            "13 Mar 2026",
            "18:10",
            self.second.conclusion,
            self.first.conclusion,
        ):
            self.assertContains(page, text)
        pair = page.context["pairs"][1]
        original = self.client.get(pair["entries"][1]["url"])
        self.assertIn("passage=12-30", original.url)
        self.assertTrue(original.url.endswith("#cited-passage"))
        reader = self.client.get(original.url)
        self.assertContains(reader, "Back to review")
        self.assertContains(reader, "compare=now#exhibit-2-2")
        later = self.client.get(self.history, {"compare": ["now", "invalid"]})
        self.assertNotContains(later, "18:10")

    def test_new_log_can_be_compared_before_a_second_review_without_saving_it(self):
        BriefRevision.objects.filter(pk=self.second.pk).update(
            reviewed_by=None, reviewed_at=None
        )
        self.login("editor")
        briefs = reverse("cases:briefs", args=[self.case.pk])
        page = self.client.get(
            briefs, {"kind": "document", "original": str(self.log.pk)}
        )
        selection = page.context["selection"]
        self.assertContains(page, "Compare without saving")
        self.assertEqual(page.context["page"][0].last_review, self.first.pk)
        compare = reverse(
            "cases:brief_history",
            args=[self.case.pk, self.first.pk],
            query={"compare": "now", "selection": selection},
        )
        before = list(BriefRevision.objects.values().order_by("number"))
        selected = self.client.get(compare)
        self.assertContains(selected, "Selected now")
        self.assertContains(selected, "Late delivery")
        self.assertContains(selected, "Added after review")
        self.assertNotContains(selected, self.second.conclusion)
        self.assertEqual(len(selected.context["pairs"]), 2)
        self.assertEqual(
            before, list(BriefRevision.objects.values().order_by("number"))
        )
        self.assertNotContains(
            self.client.get(self.history, {"selection": selection}), "Late delivery"
        )
        link = selected.context["selected"][0]["url"]
        destination = self.client.get(link).url
        self.assertIn(str(self.log.pk), destination)
        self.assertContains(self.client.get(destination), "#selected-1")
        self.login("owner")
        self.assertEqual(self.client.get(compare).status_code, 404)
        self.login("editor")
        self.assertEqual(self.client.get(compare + "tampered").status_code, 404)
        self.log.title = "Revised name"
        self.log.save()
        self.assertRedirects(
            self.client.get(link), compare, fetch_redirect_response=False
        )
        stale = self.client.get(compare)
        self.assertContains(stale, "A selected version changed")
        self.assertNotContains(stale, "Revised name")
        self.assertContains(stale, self.first.conclusion)

    def test_picker_permissions_are_checked_before_and_after_file_reads(self):
        self.login("editor")
        page = self.client.get(
            reverse("cases:briefs", args=[self.case.pk]),
            {"kind": "document", "original": str(self.log.pk)},
        )
        selected = {"compare": "now", "selection": page.context["selection"]}

        def downgrade(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).update(role="viewer")

        with patch("cases.briefs.verify_file_contents", side_effect=downgrade):
            self.assertEqual(self.client.get(self.history, selected).status_code, 403)
        with patch("cases.briefs.verify_file_contents") as verify:
            self.assertEqual(self.client.get(self.history, selected).status_code, 403)
            verify.assert_not_called()
        self.assertContains(self.client.get(self.compare), self.first.conclusion)

    def test_change_to_file_key_or_size_while_verifying_hides_the_exhibit(self):
        gate = ImageEvidence.objects.filter(pk=self.gate.pk)
        for change in ({"file": "missing.png"}, {"byte_size": self.gate.byte_size + 1}):

            def replace(*args, fields=change, **kwargs):
                verify_file_contents(*args, **kwargs)
                gate.update(**fields)

            with (
                self.subTest(change=change),
                patch("cases.briefs.verify_file_contents", side_effect=replace),
            ):
                page = self.client.get(self.history)
                self.assertNotContains(page, "17:56")
                self.assertContains(page, "Partial history")
            gate.update(file=self.gate.file.name, byte_size=self.gate.byte_size)

    def test_checksum_only_difference_is_visible_in_the_reviewed_column(self):
        changed = self.first.exhibits[0] | {"include_checksum": True}
        BriefRevision.objects.filter(pk=self.second.pk).update(exhibits=[changed])
        page = self.client.get(self.compare)
        self.assertEqual(page.context["pairs"][0]["change"], "Changed citation")
        self.assertContains(page, self.gate.sha256, count=1)
        self.assertNotContains(self.client.get(self.history), self.gate.sha256)

    def test_selection_gaps_do_not_claim_a_point_was_added_or_omitted(self):
        revisions = BriefRevision.objects.filter(pk=self.second.pk)
        revisions.update(exhibits=self.second.exhibits[1:])
        self.assertContains(
            self.client.get(self.compare), "Omitted from the later review"
        )
        revisions.update(created_at=ISSUED)
        gap = self.client.get(self.compare)
        self.assertContains(gap, "Later selection incomplete")
        self.assertContains(gap, "No verified match")
        self.assertNotContains(gap, "Omitted from the later review")
        self.assertNotContains(gap, "18:10")
        revisions.update(reviewed_at=None, reviewed_by=None)
        only = self.client.get(self.compare)
        self.assertContains(only, "No later revision has been issued")
        self.assertContains(only, "Still supported by the same version")

    def test_verification_budget_is_shared_and_busy_or_oversize_work_discloses_nothing(
        self,
    ):
        with patch(
            "cases.briefs.verify_file_contents", wraps=verify_file_contents
        ) as verify:
            self.client.get(self.compare)
            self.assertEqual(
                [args.args[0].pk for args in verify.call_args_list],
                [self.gate.pk, self.log.pk],
            )
            self.assertEqual(
                len({args.kwargs["deadline"] for args in verify.call_args_list}), 1
            )
        with patch("core.parsers.PREVIEW_WAITERS.acquire", return_value=False):
            self.assertNotContains(
                self.client.get(self.compare), "17:56", status_code=503
            )
        with patch("cases.briefs.MAX_BYTES", self.gate.byte_size):
            too_large = self.client.get(self.compare)
            self.assertContains(
                too_large, "Open the individual revisions", status_code=422
            )
            self.assertNotContains(too_large, "17:56", status_code=422)
            self.assertContains(self.client.get(self.history), "17:56")

    def test_delayed_publication_is_separate_and_requires_exact_input_and_order(self):
        # Here the file itself arrived in time, but extraction came later.
        _added(self.log, ISSUED - timedelta(minutes=10))
        pending = _exhibit(
            self.log, "Unprocessed document", "Contents pending.", role="unresolved"
        )
        BriefRevision.objects.filter(pk=self.first.pk).update(
            exhibits=[*self.first.exhibits, pending]
        )
        BriefRevision.objects.filter(pk=self.second.pk).update(
            exhibits=[
                *self.second.exhibits[:2],
                self.second.exhibits[2] | {"version": pending["version"]},
            ]
        )
        run, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(self.log.pk)}],
        )
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete")
        history = self.client.get(self.history)
        self.assertContains(history, "Unprocessed document")
        self.assertNotContains(history, "Native text")
        self.assertNotContains(history, str(run.pk))
        self.assertNotContains(history, "18:10")
        comparison = self.client.get(self.compare)
        self.assertContains(comparison, "Published after review")
        self.assertContains(comparison, str(run.pk))
        self.assertNotContains(comparison, "Actual handover")
        link = comparison.context["pairs"][2]["extraction"]["url"]
        destination = self.client.get(link).url
        self.assertIn(str(run.pk), destination)
        self.assertContains(self.client.get(destination), "#change-3")
        result = run.result
        with patch("core.analysis.worker.process_run") as worker:
            for invalid in (
                {"started_at": None},
                {"started_at": result.created_at + timedelta(seconds=1)},
                {"started_at": run.created_at - timedelta(seconds=1)},
                {"finished_at": None},
                {"finished_at": ISSUED},
                {"inputs": run.inputs * 2},
                {"inputs": [run.inputs[0] | {"sha256": "9" * 64}]},
            ):
                AnalysisRun.objects.filter(pk=run.pk).update(**invalid)
                page = self.client.get(self.compare)
                self.assertNotContains(page, str(run.pk))
                self.assertContains(page, "No verified single-document extraction time")
                self.assertRedirects(
                    self.client.get(link), self.compare, fetch_redirect_response=False
                )
                AnalysisRun.objects.filter(pk=run.pk).update(
                    inputs=run.inputs,
                    started_at=run.started_at,
                    finished_at=run.finished_at,
                )
            for invalid in (
                {"method_version": "unknown"},
                {"operation": "ocr"},
                {"external_processing": True},
                {"source_inputs": []},
            ):
                type(result).objects.filter(pk=result.pk).update(
                    provenance=result.provenance | invalid
                )
                self.assertNotContains(self.client.get(self.compare), str(run.pk))
        worker.assert_not_called()

    def test_viewers_owners_editors_and_lost_access_during_storage_checks(self):
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            self.assertContains(self.client.get(self.history), self.first.conclusion)
        self.login("outsider")
        with patch("cases.briefs.verify_file_contents") as verify:
            self.assertEqual(self.client.get(self.compare).status_code, 404)
            self.assertEqual(
                self.client.get(
                    reverse(
                        "cases:brief_history", args=[self.other_case.pk, self.first.pk]
                    )
                ).status_code,
                404,
            )
        verify.assert_not_called()
        self.login("viewer")

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()

        with patch("cases.briefs.verify_file_contents", side_effect=revoke):
            self.assertEqual(self.client.get(self.history).status_code, 404)
        self.assertEqual(self.client.get(self.history).status_code, 404)

    def test_missing_bytes_backdated_edits_and_source_links_fail_closed(self):
        url = self.client.get(self.history).context["pairs"][1]["entries"][0]["url"]
        TextEvidence.objects.filter(pk=self.roster.pk).update(
            title="Current name", edited_at=ISSUED - timedelta(minutes=5)
        )
        page = self.client.get(self.history)
        self.assertContains(page, "Partial history")
        self.assertContains(page, "17:56")
        for hidden in (
            "Current name",
            "Posted roster",
            self.first.conclusion,
            "Who was present?",
            "Gate handover",
        ):
            self.assertNotContains(page, hidden)
        self.assertRedirects(
            self.client.get(url), self.history, fetch_redirect_response=False
        )
        compare = self.client.get(self.compare)
        current = compare.context["pairs"][1]["current"]
        destination = self.client.get(current).url
        self.assertIn(str(self.roster.pk), destination)
        self.assertContains(self.client.get(destination), "#change-2")
        TextEvidence.objects.filter(pk=self.roster.pk).update(edited_at=timezone.now())
        self.assertRedirects(
            self.client.get(current), self.compare, fetch_redirect_response=False
        )
        Path(self.gate.file.path).write_bytes(b"different")
        self.assertNotContains(self.client.get(self.compare), "17:56")

    def test_archival_during_file_read_and_restore_do_not_reinstate_coverage(self):
        def archive(*args, **kwargs):
            TextEvidence.objects.filter(pk=self.roster.pk).update(
                is_archived=True,
                archive_changed_by=self.case.owner,
                archive_changed_at=timezone.now(),
            )

        with patch("cases.briefs.verify_file_contents", side_effect=archive):
            page = self.client.get(self.history)
        self.assertNotContains(page, "Posted roster")
        self.assertNotContains(
            self.client.get(self.compare), "Inspect current original"
        )
        TextEvidence.objects.filter(pk=self.roster.pk).update(is_archived=False)
        self.assertNotContains(self.client.get(self.history), "Posted roster")

    def test_missing_version_late_source_and_cross_case_citation_do_not_resolve(self):
        peer = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Other case",
            body="Peer",
        )
        _added(peer, ISSUED - timedelta(days=2))
        for invalid in (
            self.first.exhibits[1] | {"version": ""},
            self.first.exhibits[1] | {"ref": "text:invalid"},
            _exhibit(peer, "Peer disclosure", "Peer"),
            self.second.exhibits[2],
        ):
            BriefRevision.objects.filter(pk=self.first.pk).update(
                exhibits=[self.first.exhibits[0], invalid]
            )
            earlier = self.client.get(self.history)
            self.assertContains(earlier, "Partial history")
            self.assertContains(earlier, "17:56")
            for hidden in (
                "Posted roster",
                "Peer disclosure",
                "18:10",
                str(peer.pk)[:8],
                self.first.conclusion,
            ):
                self.assertNotContains(earlier, hidden)
        BriefRevision.objects.filter(pk=self.first.pk).update(created_at=LATER)
        self.assertContains(
            self.client.get(self.history), "selection or its timing cannot be verified"
        )

    def test_sender_and_case_must_already_exist_when_the_selection_was_made(self):
        message = _added(
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                title="Shift change",
                sender=self.person,
                recipient=self.person,
                body="The gate is closed.",
            ),
            ISSUED - timedelta(minutes=2),
        )
        entry = _exhibit(message, "Quoted message", "The gate is closed.", quote=True)
        revision = _issued(
            self.case, self.case.owner, ISSUED, [entry], "Account of the gate"
        )
        url = reverse("cases:brief_history", args=[self.case.pk, revision.pk])
        for late in (ISSUED, message.created_at):
            with self.subTest(late=late):
                type(self.person).objects.filter(pk=self.person.pk).update(
                    created_at=late + timedelta(microseconds=1)
                )
                self.assertNotContains(self.client.get(url), "Quoted message")
        type(self.person).objects.filter(pk=self.person.pk).update(
            created_at=message.created_at
        )
        self.assertContains(self.client.get(url), "Quoted message")
        type(self.case).objects.filter(pk=self.case.pk).update(created_at=ISSUED)
        self.assertNotContains(self.client.get(url), "Quoted message")

    def test_retracted_attribution_and_renamed_person_do_not_rewrite_a_quote(self):
        author = self.person
        author.first_name = "Rowan"
        author.save()
        link = WrittenAttribution.objects.create(
            case=self.case,
            person=author,
            text_evidence=self.roster,
            start=0,
            end=len(self.roster.body),
            source_sha256=self.roster.sha256,
            text_sha256=sha256(self.roster.body.encode()).hexdigest(),
            confirmed=True,
            attributed_by=self.case.owner,
        )
        entry = _exhibit(
            self.roster, "Attributed account", "Handover at 18:00.", quote=True
        )
        revision = _issued(
            self.case, self.case.owner, timezone.now(), [entry], "Attributed rationale"
        )
        BriefRevision.objects.filter(pk=revision.pk).update(
            created_at=revision.reviewed_at
        )
        url = reverse("cases:brief_history", args=[self.case.pk, revision.pk])
        self.assertContains(self.client.get(url), "Attributed rationale")
        type(author).objects.filter(pk=author.pk).update(
            created_at=ISSUED - timedelta(hours=2)
        )
        WrittenAttribution.objects.filter(pk=link.pk).update(
            created_at=self.roster.created_at - timedelta(microseconds=1)
        )
        self.assertNotContains(self.client.get(url), "Attributed rationale")
        WrittenAttribution.objects.filter(pk=link.pk).update(created_at=link.created_at)
        author.first_name = "Changed contact"
        author.save()
        changed = self.client.get(url)
        self.assertContains(
            changed, "quoted span or its attribution cannot be verified"
        )
        self.assertNotContains(changed, "Changed contact")
        self.assertNotContains(changed, "Attributed account")
        author.first_name = "Rowan"
        author.save()
        link.delete()
        self.assertNotContains(self.client.get(url), "Attributed rationale")
