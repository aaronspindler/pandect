"""Exercise retained image ordering, exact retries, and published-source reuse."""

from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from cases.models import CaseMembership
from core.analysis.tests.test_openai_gateway import OPENAI
from core.analysis.tests.testing import external_grant_kwargs
from core.analysis.worker import process_run
from core.models import AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from image.models import ImageEvidence
from people.models import Person
from phone.analysis.screenshot_messages import OPERATION
from phone.models import ScreenshotImportReview, TextMessageEvidence
from phone.screenshot_imports import get_review, publish_ready, save_review
from phone.screenshot_retained import start_retained_review
from phone.tests.test_screenshot_imports import bubble, upload


@override_settings(PANDECT_AI_GATEWAY=OPENAI)
class RetainedScreenshotTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.editor = self.users["editor"]
        self.owner = self.users["owner"]
        self.other = Person.objects.create(case=self.case, first_name="Other person")
        external_grant_kwargs(self.case, OPERATION)
        self.login("editor")
        self.picker = reverse("phone:screenshot_import_retained", args=[self.case.pk])

    def _image(self, title, width=120, **extra):
        return ImageEvidence.objects.create(
            uploaded_by=self.editor,
            case=extra.pop("case", self.case),
            title=title,
            file=extra.pop("file", upload(title + ".png", (width, 140))),
            **extra,
        )

    def _prepare(self, images, *, token=None, app="imessage"):
        return self.client.post(
            self.picker,
            {
                "image": [str(image.pk) for image in images],
                "picker_action": "prepare",
                "app": app,
                "submission_id": str(token or uuid4()),
            },
        )

    def _publish_one(self, image, text):
        run, publications = start_retained_review(
            self.editor, self.case.pk, [str(image.pk)], "imessage", uuid4()
        )
        self.assertFalse(publications)
        with patch(
            "core.analysis.gateway.GatewayClient.image_json",
            return_value={
                "messages": [bubble(text), bubble("Held", y=0.6, partial=True)],
                "partial": False,
                "group": False,
            },
        ) as vision:
            process_run(run.pk)
        vision.assert_called_once()
        review = get_review(self.editor, self.case.pk, run.pk)
        revision = save_review(
            self.editor,
            self.case.pk,
            run.pk,
            review["revision"],
            people={"left": str(self.person.pk), "right": str(self.other.pk)},
            order=[str(image.pk)],
            rows={
                review["rows"][0]["id"]: {
                    "time_kind": "estimated_date",
                    "time_value": "2026-11-12",
                }
            },
        )
        publish_ready(self.editor, self.case.pk, run.pk, revision)
        saved = TextMessageEvidence.objects.get(case=self.case, body=text)
        return run, saved

    def _review_url(self, run):
        return reverse("phone:screenshot_review", args=[self.case.pk, run.pk])

    def test_picker_order_and_exact_preparation_replay(self):
        first = self._image("First")
        second = self._image("Second", 121)
        same_bytes = self._image("Separate original with equal bytes")
        url = self.picker + f"?image={first.pk}"
        response = self.client.get(url)
        self.assertContains(response, "Selected screenshots (1/8)")
        response = self.client.post(
            url,
            {"image": str(first.pk), "picker_action": f"add:{second.pk}"},
        )
        self.assertEqual(
            parse_qs(urlsplit(response.url).query)["image"],
            [str(first.pk), str(second.pk)],
        )
        response = self.client.post(
            response.url,
            {
                "image": [str(first.pk), str(second.pk)],
                "picker_action": f"up:{second.pk}",
            },
        )
        self.assertEqual(
            parse_qs(urlsplit(response.url).query)["image"],
            [str(second.pk), str(first.pk)],
        )
        token = uuid4()
        response = self._prepare([second, first], token=token)
        run = AnalysisRun.objects.get(case=self.case, operation=OPERATION)
        self.assertRedirects(
            response, self._review_url(run), fetch_redirect_response=False
        )
        self.assertEqual(
            [(entry["evidence_id"], entry["sha256"]) for entry in run.inputs],
            [(str(second.pk), second.sha256), (str(first.pk), first.sha256)],
        )
        self.assertEqual(
            self._prepare([second, first], token=token).url, self._review_url(run)
        )
        for images, app in (
            ([second, same_bytes], "imessage"),
            ([first, second], "imessage"),
            ([second, first], "whatsapp"),
        ):
            self.assertContains(
                self._prepare(images, token=token, app=app),
                "different screenshots or app",
                status_code=409,
            )
        self.assertEqual(ImageEvidence.objects.filter(case=self.case).count(), 3)
        self.assertEqual(AnalysisRun.objects.filter(case=self.case).count(), 1)

    def test_requires_current_edit_access_and_active_same_case_sources(self):
        image = self._image("Available")
        foreign = self._image("Other case title", case=self.other_case)
        archived = self._image(
            "Prior source",
            121,
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.owner,
        )
        self.assertNotContains(self.client.get(self.picker), foreign.title)
        self.assertNotContains(self.client.get(self.picker), archived.title)
        for unavailable in (foreign, archived):
            response = self._prepare([image, unavailable])
            self.assertContains(response, "Choose active screenshots", status_code=409)
            self.assertNotContains(response, unavailable.title, status_code=409)
            self.assertEqual(response.context["selection"], [image])
        self.login("viewer")
        self.assertEqual(self.client.get(self.picker).status_code, 403)
        self.assertEqual(self._prepare([image]).status_code, 403)
        self.login("outsider")
        self.assertEqual(self._prepare([image]).status_code, 404)
        self.assertFalse(AnalysisRun.objects.filter(case=self.case).exists())

        self.login("editor")
        self.assertEqual(self._prepare([image]).status_code, 302)
        run = AnalysisRun.objects.get(case=self.case)
        CaseMembership.objects.filter(case=self.case, user=self.editor).delete()
        self.assertEqual(self.client.get(self.picker).status_code, 404)
        with patch("core.analysis.gateway.GatewayClient.image_json") as vision:
            process_run(run.pk)
        vision.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.error_code, "access_removed")

    def test_checks_file_batch_count_and_duplicate_byte_limits(self):
        first = self._image("One")
        second = self._image("Two", 121)
        duplicate = self._image("Equal bytes")
        self.assertContains(
            self._prepare([first, duplicate]),
            "different original bytes",
            status_code=409,
        )
        with self.settings(PANDECT_MAX_SCREENSHOT_FILE_BYTES=first.byte_size - 1):
            self.assertContains(
                self._prepare([first]), "per-image limit", status_code=409
            )
        with self.settings(
            PANDECT_MAX_SCREENSHOT_BATCH_BYTES=first.byte_size + second.byte_size - 1
        ):
            self.assertContains(
                self._prepare([first, second]), "total size limit", status_code=409
            )
        self.assertContains(
            self._prepare([first] * 9), "Choose up to 8", status_code=409
        )
        self.assertFalse(AnalysisRun.objects.filter(case=self.case).exists())

    def test_mixed_and_all_owned_selections_keep_existing_reviews_and_sources(self):
        first = self._image("Already saved")
        second = self._image("Other earlier review", 121)
        fresh = self._image("New screenshot", 122)
        old, saved = self._publish_one(first, "Saved from the first review")
        other, _ = self._publish_one(second, "Saved from the second review")

        response = self._prepare([first, second])
        self.assertContains(response, "Earlier screenshot reviews")
        self.assertContains(response, self._review_url(old))
        self.assertContains(response, self._review_url(other))
        self.assertEqual(AnalysisRun.objects.filter(case=self.case).count(), 2)

        ScreenshotImportReview.objects.filter(run=old).delete()
        self._prepare([first, fresh, second])
        run = AnalysisRun.objects.exclude(pk__in=[old.pk, other.pk]).get(case=self.case)
        with patch(
            "core.analysis.gateway.GatewayClient.image_json",
            return_value={
                "messages": [bubble("New material")],
                "partial": False,
                "group": False,
            },
        ) as vision:
            process_run(run.pk)
        vision.assert_called_once()
        review = get_review(self.editor, self.case.pk, run.pk)
        self.assertEqual([row["text"] for row in review["rows"]], ["New material"])
        self.assertEqual(review["images"][0]["published_message_id"], saved.pk)
        self.assertIsNone(review["images"][0]["published_review"])
        self.assertEqual(review["images"][2]["published_review"], other.pk)
        self.assertEqual(
            get_review(self.editor, self.case.pk, other.pk)["counts"]["held"], 1
        )
        source_url = self.url("detail", saved, kind="text-message")
        self.assertContains(self.client.get(self._review_url(run)), source_url)
        self.assertContains(self._prepare([first, second]), source_url)
        self.assertEqual(AnalysisRun.objects.filter(case=self.case).count(), 3)

    def test_worker_reads_only_supported_integrity_checked_originals(self):
        gif = BytesIO()
        Image.new("RGB", (120, 140), "white").save(gif, format="GIF")
        image = self._image(
            "Unsupported format",
            file=SimpleUploadedFile("mislabelled.png", gif.getvalue(), "image/png"),
        )
        self.assertEqual(self._prepare([image]).status_code, 302)
        run = AnalysisRun.objects.get(case=self.case, operation=OPERATION)
        with patch("core.analysis.gateway.GatewayClient.image_json") as vision:
            process_run(run.pk)
        vision.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, AnalysisRun.Status.UNSUPPORTED)
        self.assertContains(
            self.client.get(self._review_url(run)), "Choose a JPEG or PNG screenshot."
        )
        image = self._image("Later changed")
        self.assertEqual(self._prepare([image]).status_code, 302)
        broken = AnalysisRun.objects.exclude(pk=run.pk).get(case=self.case)
        (self.media_root / image.file.name).write_bytes(b"Changed contents")
        with patch("core.analysis.gateway.GatewayClient.image_json") as vision:
            process_run(broken.pk)
        vision.assert_not_called()
        broken.refresh_from_db()
        self.assertEqual(broken.error_code, "source_changed")

    def test_new_preparation_requires_approval_and_revocation_stops_worker(self):
        image = self._image("Needs vision")
        self.assertEqual(self._prepare([image]).status_code, 302)
        run = AnalysisRun.objects.get(case=self.case, operation=OPERATION)
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        self.assertEqual(self._prepare([image]).status_code, 409)
        with patch("core.analysis.gateway.GatewayClient.image_json") as vision:
            process_run(run.pk)
        vision.assert_not_called()
        run.refresh_from_db()
        self.assertIn(
            run.error_code, {"external_processing_not_approved", "external_ai_disabled"}
        )
        self.assertEqual(AnalysisRun.objects.filter(case=self.case).count(), 1)
