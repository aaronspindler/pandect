"""Only explicitly referenced, reviewed image originals can enter an HTML import."""

from datetime import timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.analysis.operations import OPERATIONS
from core.analysis.source_selection import snapshot_sources
from core.analysis.worker import process_run
from core.models import AnalysisResult, AnalysisRun
from core.storage import retain_uploaded_originals
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from image.models import ImageEvidence
from phone.imessage_imports import confirm_import
from phone.instagram_imports import InstagramImportError, create_review, stage_upload
from phone.message_import_file_models import MessageImportFile
from phone.message_import_files import (
    REVIEW_ATTACHMENT_BYTES_LIMIT,
    attachment_manifest_sha256,
    expire_review_images,
    publish_review_file,
)
from phone.models import TextMessageEvidence
from phone.tests.test_instagram_intake import message, source_page
from phone.tests.test_message_html_parser import message_html_fixture, part


class MessageHTMLIntakeTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.doc = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Synthetic conversation",
            file=SimpleUploadedFile("messages.html", b"<html></html>"),
        )
        self.preview = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["editor"],
            operation="imessage_import",
            method_version=OPERATIONS["imessage_import"].version,
            parameters={"source_format": "html", "phase": "preview", "timezone": "UTC"},
            inputs=snapshot_sources(
                self.case, [{"kind": "document", "id": str(self.doc.pk)}]
            ),
            status="complete",
        )
        self.path = "first/photo.png"
        self.other_paths = ["second/photo.png", "third/photo.png"]
        AnalysisResult.objects.create(
            run=self.preview,
            case=self.case,
            data={
                "imessage": {"image_paths": [self.path, *self.other_paths]},
                "metrics": {"ready_rows": 1},
            },
        )
        self.url = reverse(
            "phone:imessage_image_upload", args=(self.case.pk, self.preview.pk)
        )

    def upload(self, *, path=None, color="green", filename="photo.png", content=None):
        if content is None:
            stream = BytesIO()
            Image.new("RGB", (1, 1), color).save(stream, "PNG")
            content = stream.getvalue()
        return self.client.post(
            self.url,
            {
                "path": self.path if path is None else path,
                "include_state": "1",
                "file": SimpleUploadedFile(filename, content, content_type="image/png"),
            },
            headers={"accept": "application/json"},
        )

    def test_exact_reference_retry_and_cancel(self):
        before = attachment_manifest_sha256(self.preview)
        rejected = self.upload(path="other/photo.png")
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["code"], "attachment_file_rejected")
        self.assertEqual(self.upload(filename="other.png").status_code, 409)
        self.assertEqual(
            self.upload(content=b"<html>unsupported image</html>").status_code, 409
        )
        self.assertFalse(MessageImportFile.objects.exists())
        first = self.upload()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["count"], 1)
        self.assertNotEqual(before, first.json()["manifest"])
        self.assertEqual(first.json(), self.upload().json())
        self.assertEqual(self.upload(color="red").status_code, 409)
        self.assertEqual(MessageImportFile.objects.count(), 1)
        self.assertFalse(ImageEvidence.objects.exists())
        staged = Path(MessageImportFile.objects.get().file.path)
        self.assertTrue(staged.is_file())
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, {"action": "cancel"})
        self.assertRedirects(
            response, reverse("core:evidence:list", args=[self.case.pk])
        )
        self.assertFalse(staged.exists())
        self.assertEqual(before, attachment_manifest_sha256(self.preview))

    def test_case_access_and_archive_checked_on_every_upload(self):
        for role, status in (("viewer", 403), ("outsider", 404)):
            self.login(role)
            self.assertEqual(self.upload().status_code, status)
        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.upload().status_code, 404)
        self.login("owner")
        DocumentEvidence.objects.filter(pk=self.doc.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.assertEqual(self.upload().status_code, 409)
        self.assertFalse(MessageImportFile.objects.exists())

    def test_accepts_another_attachment_after_eleven_gibibytes_are_staged(self):
        second, third = self.other_paths
        self.assertEqual(self.upload().status_code, 200)
        # Model the cumulative bytes already staged without writing GiB of fixtures.
        first = MessageImportFile.objects.filter(relative_path=self.path)
        first.update(byte_size=11 * 1024**3)
        self.assertEqual(self.upload(path=second).json()["count"], 2)
        first.update(byte_size=REVIEW_ATTACHMENT_BYTES_LIMIT)
        rejected = self.upload(path=third)
        self.assertContains(rejected, "total limit", status_code=409)
        self.assertEqual(rejected.json()["code"], "attachment_upload_blocked")
        self.assertEqual(MessageImportFile.objects.count(), 2)

    def test_html_and_instagram_share_staging_bytes_and_file_counts(self):
        actor = self.users["editor"]
        review = create_review(self.case, actor)
        content = source_page(message(content="Synthetic"))

        def upload_page():
            return stage_upload(
                self.case,
                actor,
                review.pk,
                path="message_1.json",
                kind="source",
                upload=SimpleUploadedFile("message_1.json", content),
            )

        self.assertEqual(self.upload().status_code, 200)
        size = MessageImportFile.objects.get().byte_size + len(content)
        with patch("core.evidence.capacity.MEDIA_LIMITS", ((size - 1, 2),) * 3):
            with self.assertRaisesMessage(
                InstagramImportError, "staged attachment limit"
            ):
                upload_page()
            self.assertFalse(review.files.exists())
        with patch("core.evidence.capacity.MEDIA_LIMITS", ((size * 2, 2),) * 3):
            self.assertTrue(upload_page().ready)
            response = self.upload(path=self.other_paths[0])
            self.assertContains(response, "staged attachment limit", status_code=409)
            self.assertEqual(MessageImportFile.objects.count(), 1)

    def test_different_reviewed_files_require_new_confirmation(self):
        before = attachment_manifest_sha256(self.preview)
        self.assertEqual(self.upload().status_code, 200)
        people = {
            "account": {"id": str(self.person.pk), "create": None},
            "correspondent": {"id": str(self.person.pk), "create": None},
        }
        with self.assertRaisesMessage(ValidationError, "supplied attachments changed"):
            confirm_import(
                self.users["editor"],
                self.case.pk,
                self.preview.pk,
                people,
                reviewed_manifest=before,
            )
        self.assertEqual(AnalysisRun.objects.count(), 1)

    def test_gallery_preserves_who_supplied_the_bytes(self):
        self.assertEqual(self.upload().status_code, 200)
        staged = MessageImportFile.objects.get()
        with retain_uploaded_originals() as originals:
            image = publish_review_file(
                staged, self.users["owner"], originals, kind="image"
            )
        self.assertEqual(image.uploaded_by_id, self.users["editor"].pk)
        self.assertEqual(image.sha256, staged.sha256)

    def test_publication_rejects_a_staged_original_that_grew(self):
        self.assertEqual(self.upload().status_code, 200)
        staged = MessageImportFile.objects.get()
        with Path(staged.file.path).open("ab") as file:
            file.write(b"unexpected bytes")
        with (
            self.assertRaises(AnalysisError) as error,
            retain_uploaded_originals() as originals,
        ):
            publish_review_file(staged, self.users["owner"], originals, kind="image")
        self.assertEqual(error.exception.code, "source_changed")
        self.assertFalse(ImageEvidence.objects.exists())

    def test_expiry_removes_pending_bytes_and_rejects_stale_uploads(self):
        self.assertEqual(self.upload().status_code, 200)
        staged = Path(MessageImportFile.objects.get().file.path)
        expire_review_images.call(str(self.case.pk), str(self.preview.pk))
        self.assertTrue(staged.exists())
        AnalysisRun.objects.filter(pk=self.preview.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        self.assertContains(self.upload(), "expired", status_code=409)
        with self.captureOnCommitCallbacks(execute=True):
            expire_review_images.call(str(self.case.pk), str(self.preview.pk))
        self.assertFalse(staged.exists())
        self.assertFalse(MessageImportFile.objects.exists())


class MessageHTMLReportTests(EvidenceViewTestMixin, TestCase):
    def test_reupload_reuses_original_and_report_includes_missing_local_file(self):
        self.login("editor")
        mixed = message_html_fixture(
            part('<span class="bubble">A caption</span>')
            + part(
                '<span class="attachment_error">'
                "Unable to locate attachment: lost.png</span>"
            ),
        )
        only_photo = message_html_fixture(
            part(
                '<div class="attachment"><img src="attachments/first/absent.png"></div>'
            ),
            native_id=UUID(int=2),
        )
        html = (mixed + only_photo).encode()
        upload_url = reverse("phone:imessage_html_upload", args=[self.case.pk])
        self.assertContains(self.client.get(upload_url), "Conversation HTML")
        for _ in range(2):
            response = self.client.post(
                upload_url,
                {
                    "submission_id": uuid4(),
                    "timezone": "UTC",
                    "confirm_timezone": "on",
                    "file": SimpleUploadedFile("chat.html", html),
                },
            )
            self.assertEqual(response.status_code, 302)
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        preview = AnalysisRun.objects.latest("created_at")
        self.assertNotIn(
            process_run(preview.pk), ("imessage_invalid_format", "processing_failed")
        )
        review = self.client.get(response.url)
        self.assertContains(review, "Attachments folder")
        self.assertContains(review, "1 attachment marked unavailable")
        final = self.client.post(
            response.url,
            {
                "attachment_manifest_sha256": attachment_manifest_sha256(preview),
                "account-person": "create",
                "account-first_name": "Export account",
                "correspondent-person": "create",
                "correspondent-first_name": "Correspondent",
                "direct_chat": "on",
                "confirm": "on",
            },
        )
        self.assertEqual(final.status_code, 302)
        run = AnalysisRun.objects.get(parameters__phase="import")
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "partial", run.error_code)
        self.assertEqual(TextMessageEvidence.objects.count(), 1)
        self.assertFalse(ImageEvidence.objects.exists())
        page = self.client.get(final.url, {"rows": "unavailable", "page": 1})
        self.assertContains(page, "Showing 1–2 of 2 unavailable attachments")
        self.assertContains(page, "lost.png")
        self.assertContains(page, "absent.png")
        self.assertContains(page, "Source part 2")
        excluded = self.client.get(final.url, {"rows": "excluded", "page": 1})
        self.assertContains(excluded, "No referenced attachment file was supplied")
        self.assertNotContains(excluded, "imessage_source_changed")
