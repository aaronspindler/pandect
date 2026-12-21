"""Private native intake, review, and publication for phone screenshots."""

from unittest.mock import patch
from uuid import UUID, uuid4

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.tests.test_openai_gateway import OPENAI
from core.analysis.tests.testing import external_grant_kwargs
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from image.models import ImageEvidence
from people.models import Person
from phone.analysis.screenshot_messages import OPERATION
from phone.models import TextMessageEvidence
from phone.screenshot_models import ScreenshotMessageContext, ScreenshotMessageSource
from phone.tests.test_screenshot_extraction import (
    candidate,
    model_output,
    synthetic_chat,
)
from text.models import TextEvidence

OVERLAP_TEXT = "Synthetic message present in two screenshots"
NEXT_TEXT = "Synthetic message still awaiting a date"


def selected_files():
    return [
        SimpleUploadedFile(name, synthetic_chat(dark=dark), "image/png")
        for name, dark in (("first.png", False), ("second.png", True))
    ]


def process_example(run_id):
    with patch(
        "core.analysis.gateway.GatewayClient.image_json",
        side_effect=[
            model_output(candidate(text=OVERLAP_TEXT)),
            model_output(
                candidate(text=OVERLAP_TEXT),
                candidate(text=NEXT_TEXT, side="right", region=[0.33, 0.55, 0.91, 0.6]),
            ),
        ],
    ):
        process_run(run_id)


@override_settings(PANDECT_AI_GATEWAY=OPENAI)
class ScreenshotReviewViewTests(EvidenceViewTestMixin, TestCase):
    def upload(self):
        return reverse("phone:screenshot_upload", args=[self.case.pk])

    def test_upload_explains_the_effective_vision_destination(self):
        self.login("editor")
        self.assertContains(
            self.client.get(self.upload()), "Preparation sends image previews to"
        )
        with override_settings(PANDECT_AIRGAP=True):
            response = self.client.get(self.upload())
            self.assertContains(response, "Screenshot processing is unavailable")
            self.assertNotContains(response, "Preparation sends image previews to")
            self.assertNotContains(response, "Prepare message review")
            self.assertNotContains(response, 'type="file"')
            image_url = reverse(
                "core:evidence:create", args=[self.case.pk], query={"kind": "image"}
            )
            self.assertContains(response, f'href="{image_url}"')
            self.assertEqual(self.client.get(image_url).status_code, 200)
            settings_url = reverse(
                "cases:case_settings", args=[self.case.pk], fragment="ai-processing"
            )
            self.assertNotContains(response, f'href="{settings_url}"')
            self.login("owner")
            self.assertContains(
                self.client.get(self.upload()), f'href="{settings_url}"'
            )

    def review(self, run_id, **query):
        return reverse(
            "phone:screenshot_review", args=[self.case.pk, run_id], query=query
        )

    def prepare(self):
        external_grant_kwargs(self.case, OPERATION)
        self.login("editor")
        response = self.client.post(
            self.upload(),
            {
                "submission_id": uuid4(),
                "app": "messenger",
                "files": selected_files(),
            },
        )
        self.assertEqual(response.status_code, 302)
        run_id = UUID(response.url.rstrip("/").rsplit("/", 1)[-1])
        self.assertContains(self.client.get(response.url), "return from Processing")
        process_example(run_id)
        run = AnalysisRun.objects.get(pk=run_id)
        self.assertEqual(run.status, "complete", run.error_code)
        return run_id

    def action(self, run_id, action, data, **query):
        response = self.client.get(self.review(run_id, **query))
        self.assertEqual(response.status_code, 200)
        return self.client.post(
            self.review(run_id, **query),
            {
                "revision": response.context["review"]["revision"],
                "action": action,
                "approved": [
                    row["approval"]
                    for row in response.context["review"]["rows"]
                    if row["state"] == "ready"
                ],
                **data,
            },
        )

    def test_native_batch_review_saves_one_overlap_and_leaves_other_rows_held(self):
        run_id = self.prepare()
        processing_url = reverse("core:analysis:processing", args=[self.case.pk])
        processing = self.client.get(processing_url)
        self.assertEqual(
            [run.pk for run in processing.context["message_reviews"]], [run_id]
        )
        self.assertContains(processing, f'href="{self.review(run_id)}"')
        pending = self.client.get(processing_url, {"reviews": "messages"})
        self.assertEqual([run.pk for run in pending.context["page_obj"]], [run_id])
        self.login("viewer")
        self.assertNotContains(
            self.client.get(processing_url), f'href="{self.review(run_id)}"'
        )
        self.login("editor")
        analysis_url = reverse("core:analysis:detail", args=(self.case.pk, run_id))
        self.assertRedirects(self.client.get(analysis_url), self.review(run_id))
        self.assertContains(
            self.client.get(analysis_url + "?processing=1"), "Review screenshot import"
        )
        response = self.client.get(self.review(run_id))
        self.assertContains(response, "Facebook Messenger")
        self.assertContains(response, OVERLAP_TEXT)
        self.assertContains(response, "Possible overlaps")
        self.assertEqual(ImageEvidence.objects.filter(case=self.case).count(), 2)
        self.assertFalse(TextMessageEvidence.objects.filter(case=self.case).exists())

        people = self.action(
            run_id,
            "people",
            {
                "left-person": self.person.pk,
                "right-person": "create",
                "right-first_name": "New",
                "right-last_name": "Participant",
                "direct_chat": "on",
            },
        )
        self.assertRedirects(people, self.review(run_id))
        self.assertTrue(
            Person.objects.filter(
                case=self.case, first_name="New", last_name="Participant"
            ).exists()
        )
        self.assertRedirects(
            self.action(run_id, "order", {"position_1": 1, "position_2": 2}),
            self.review(run_id),
        )
        review = self.client.get(self.review(run_id)).context["review"]
        suggestion = review["suggestions"][0]
        overlap = self.client.get(self.review(run_id, overlap=suggestion["id"]))
        self.assertContains(overlap, "Possible overlap region in screenshot", count=2)
        self.assertRedirects(
            self.action(
                run_id, "match", {"decision": "match"}, overlap=suggestion["id"]
            ),
            self.review(run_id),
        )
        row_id = suggestion["first"]["id"]
        self.assertRedirects(
            self.action(
                run_id,
                "message",
                {
                    "text": OVERLAP_TEXT,
                    "side": "left",
                    "time_kind": "estimated_date",
                    "estimated_date": "2026-07-29",
                },
                message=row_id,
            ),
            self.review(run_id),
        )
        response = self.client.get(self.review(run_id))
        self.assertContains(response, "Approve 1 ready message")
        self.assertContains(response, "1 to review")
        held_page = self.client.get(
            self.review(
                run_id, state="held", page=1, return_intake="page=2&state=archived"
            )
        )
        self.assertContains(
            held_page, "Approve 1 ready message across all pages and filters"
        )
        self.assertContains(held_page, "Review all ready messages")
        (held_row,) = held_page.context["rows_page"]
        detail = self.client.get(held_row["review_url"])
        self.assertContains(detail, "state=held&amp;page=1")
        returned = self.client.get(detail.context["review_url"])
        self.assertEqual(
            returned.context["back_url"],
            reverse(
                "core:evidence:create",
                args=[self.case.pk],
                query={"page": 2, "state": "archived"},
                fragment="import-records-heading",
            ),
        )
        approval = {
            "revision": response.context["review"]["revision"],
            "action": "publish",
            "approved": [suggestion["id"]],
        }
        for _ in range(2):
            self.assertRedirects(
                self.client.post(self.review(run_id), approval), self.review(run_id)
            )
        self.assertEqual(
            [
                run.pk
                for run in self.client.get(processing_url).context["message_reviews"]
            ],
            [run_id],
        )
        message = TextMessageEvidence.objects.get(case=self.case)
        self.assertEqual(message.body, OVERLAP_TEXT)
        self.assertEqual(message.sender, self.person)
        self.assertIsNone(message.occurred_at)
        self.assertEqual(
            ScreenshotMessageSource.objects.filter(
                case=self.case, message=message
            ).count(),
            2,
        )
        context = ScreenshotMessageContext.objects.get(case=self.case, message=message)
        self.assertEqual(context.estimated_date.isoformat(), "2026-07-29")

        review = self.client.get(self.review(run_id)).context["review"]
        held = next(row for row in review["rows"] if row["state"] == "held")
        original_time = self.text()
        self.assertRedirects(
            self.action(
                run_id,
                "message",
                {
                    "text": "Corrected synthetic outgoing text",
                    "side": "right",
                    "time_kind": "evidence",
                    "local_datetime": "2026-07-29T09:00",
                    "time_zone": "America/Toronto",
                    "time_source": self.url("detail", original_time),
                },
                message=held["id"],
                state="held",
                page=1,
            ),
            self.review(run_id, state="held", page=1, reviewed=held["id"])
            + f"#review-{held['id']}",
        )
        returned = self.client.get(
            self.review(run_id, state="held", page=1, reviewed=held["id"])
        )
        self.assertContains(returned, "outside the current view")
        self.assertRedirects(self.action(run_id, "publish", {}), self.review(run_id))
        self.assertEqual(TextMessageEvidence.objects.filter(case=self.case).count(), 2)
        self.assertContains(
            self.client.get(self.review(run_id, message=held["id"])),
            "Corrected synthetic outgoing text",
        )
        self.assertTrue(
            ScreenshotMessageContext.objects.filter(
                case=self.case, time_source_id=original_time.pk
            ).exists()
        )
        self.assertEqual(self.client.get(processing_url).context["message_reviews"], [])
        remaining = TextMessageEvidence.objects.exclude(pk=message.pk).get(
            case=self.case
        )
        set_evidence_archive(
            self.users["editor"],
            self.case.pk,
            "text-message",
            message.pk,
            archived=True,
        )
        response = self.client.get(self.review(run_id))
        self.assertContains(response, "View conversation")
        self.assertIn(f"focus={remaining.pk}", response.context["conversation_url"])

    def test_duplicate_intake_can_reuse_and_explicitly_retain_separate_originals(self):
        initial = self.prepare()
        inputs = AnalysisRun.objects.get(pk=initial).inputs
        key = uuid4()

        def submit(**choices):
            return self.client.post(
                self.upload(),
                {
                    "submission_id": key,
                    "app": "messenger",
                    "files": selected_files(),
                    **choices,
                },
            )

        blocked = submit()
        self.assertContains(blocked, "Add duplicate anyway", count=2, status_code=409)
        self.assertEqual(ImageEvidence.objects.filter(case=self.case).count(), 2)
        first, second = blocked.context["duplicates"]
        choices = {
            "duplicate_" + first["checksum"]: inputs[0]["evidence_id"],
            "duplicate_" + second["checksum"]: "add",
            "confirmation_" + second["checksum"]: "invalid",
        }
        invalid = submit(**choices)
        self.assertContains(invalid, "Choose an action", count=2, status_code=409)
        choices["confirmation_" + second["checksum"]] = second["review"].confirmation
        response = submit(**choices)
        self.assertEqual(response.status_code, 302)
        prepared = AnalysisRun.objects.get(
            case=self.case, operation=OPERATION, submission_id=key
        )
        self.assertEqual(prepared.inputs[0]["evidence_id"], inputs[0]["evidence_id"])
        self.assertNotEqual(prepared.inputs[1]["evidence_id"], inputs[1]["evidence_id"])
        self.assertEqual(submit().url, response.url)
        self.assertEqual(ImageEvidence.objects.filter(case=self.case).count(), 3)

    def test_explicit_message_comparison_access_and_adjacent_choices(self):
        run_id = self.prepare()
        self.action(run_id, "order", {"position_1": 1, "position_2": 2})
        review = self.client.get(self.review(run_id)).context["review"]
        first, _, held = review["rows"]
        row = self.client.get(self.review(run_id, message=first["id"]))
        self.assertContains(row, "Compare with a message in the next screenshot")
        key = f"{first['id']}|{held['id']}"
        self.assertContains(row, key)
        self.assertNotIn(key, {pair["id"] for pair in review["suggestions"]})
        self.assertRedirects(
            self.action(run_id, "match", {"decision": "separate"}, overlap=key),
            self.review(run_id),
        )
        matched = self.client.get(self.review(run_id, overlap=key))
        self.assertContains(matched, "Possible overlap region in screenshot", count=2)
        self.assertEqual(matched.context["overlap"]["decision"], "separate")
        self.assertEqual(
            self.client.get(
                self.review(run_id, overlap=f"{held['id']}|{first['id']}")
            ).status_code,
            404,
        )

    def test_review_and_upload_require_current_edit_access(self):
        run_id = self.prepare()
        for role, status in (("viewer", 403), ("outsider", 404)):
            self.login(role)
            with self.subTest(role=role):
                self.assertEqual(
                    self.client.get(self.review(run_id)).status_code, status
                )
                self.assertEqual(
                    self.client.post(
                        self.upload(), {"files": selected_files()}
                    ).status_code,
                    status,
                )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.login("editor")
        self.assertEqual(
            self.client.post(
                self.review(run_id), {"action": "publish", "revision": 0}
            ).status_code,
            404,
        )
        self.assertFalse(TextMessageEvidence.objects.filter(case=self.case).exists())

    def test_an_evidence_timestamp_can_only_link_the_current_case(self):
        run_id = self.prepare()
        foreign_text = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Other case clock",
            body="Synthetic unrelated contents",
        )
        review = self.client.get(self.review(run_id)).context["review"]
        row_id = review["rows"][0]["id"]
        response = self.action(
            run_id,
            "message",
            {
                "text": OVERLAP_TEXT,
                "side": "left",
                "time_kind": "evidence",
                "local_datetime": "2026-07-29T09:00",
                "time_zone": "UTC",
                "time_source": self.url("detail", foreign_text, case=self.other_case),
            },
            message=row_id,
        )
        self.assertContains(
            response, "Enter an evidence link from this case.", status_code=400
        )

    @override_settings(PANDECT_MAX_SCREENSHOT_BATCH_BYTES=32)
    def test_native_upload_enforces_aggregate_limit_before_preparation(self):
        self.login("editor")
        response = self.client.post(
            self.upload(),
            {"submission_id": uuid4(), "app": "imessage", "files": selected_files()},
        )
        self.assertContains(
            response, "Choose screenshots within the displayed limits.", status_code=400
        )
        self.assertFalse(ImageEvidence.objects.filter(case=self.case).exists())

    def test_ordinary_uploads_still_accept_one_file_part(self):
        self.login("editor")
        response = self.client.post(
            self.url("create"),
            {"kind": "image", "title": "Synthetic", "file": selected_files()},
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ImageEvidence.objects.filter(case=self.case).exists())

    def test_native_screenshot_count_overflow_renders_the_form(self):
        self.client = Client(enforce_csrf_checks=True)
        self.login("editor")
        self.assertEqual(self.client.get(self.upload()).status_code, 200)
        limit = settings.PANDECT_MAX_SCREENSHOT_FILES
        response = self.client.post(
            self.upload(),
            {
                "csrfmiddlewaretoken": self.client.cookies[
                    settings.CSRF_COOKIE_NAME
                ].value,
                "submission_id": uuid4(),
                "app": "imessage",
                "files": [
                    SimpleUploadedFile(f"capture-{index}.png", b"synthetic image")
                    for index in range(limit + 1)
                ],
            },
        )
        self.assertContains(
            response, f"Choose up to {limit} screenshots.", status_code=400
        )
        self.assertIn("files", response.context["form"].errors)
        self.assertFalse(ImageEvidence.objects.filter(case=self.case).exists())
        self.assertFalse(AnalysisRun.objects.filter(case=self.case).exists())
