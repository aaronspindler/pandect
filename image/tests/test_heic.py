"""Regression controls for the HEIC qualification. No external tool in CI."""

from hashlib import sha256
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase

from cases.models import CaseMembership
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.tests.testing import EvidenceViewTestMixin
from image.models import ImageEvidence
from image.tests.heic_study import interpret, read_tags
from image.tests.testing import jpeg_bytes


class HeicAttributionTests(SimpleTestCase):
    def test_main_and_primary_reference_do_not_prove_attachment(self):
        tags = {
            "QuickTime:Meta:Main:ID-pitm:PrimaryItemReference": 1,
            "EXIF:ExifIFD:Main:ID-36867:DateTimeOriginal": "2026:12:13 17:56:00",
            "EXIF:ExifIFD:Main:ID-36881:OffsetTimeOriginal": "-05:00",
            "EXIF:ExifIFD:Main:ID-36880:OffsetTime": "+02:00",
        }
        self.assertEqual(interpret(tags, attached=True), "2026-12-13T17:56:00-05:00")
        self.assertEqual(interpret(tags, attached=False), "unattributed")
        del tags["EXIF:ExifIFD:Main:ID-36881:OffsetTimeOriginal"]
        self.assertEqual(interpret(tags, attached=True), "local time only")

    def test_keep_all_claims_and_withhold_uncertain_readings(self):
        tags = {
            "EXIF:ExifIFD:Main:DateTimeOriginal": "2026:12:13 17:56:00",
            "EXIF:ExifIFD:Main:OffsetTimeOriginal": "-05:00",
        }
        for group, claim in (
            ("EXIF:ExifIFD:Doc1:Copy1:DateTimeOriginal", "2026:12:13 18:03:00"),
            ("XMP:XMP-exif:Main:Copy1:DateTimeOriginal", "2026:12:13 18:07:00-05:00"),
            ("EXIF:ExifIFD:Main:Copy1:OffsetTimeOriginal", "+01:00"),
            ("ExifTool:Main:Warning", "Truncated"),
        ):
            with self.subTest(group=group):
                self.assertEqual(
                    interpret(tags | {group: claim}, attached=True), "inconclusive"
                )
        self.assertEqual(interpret({}, attached=True), "no capture tag")
        self.assertEqual(
            interpret(
                {"EXIF:ExifIFD:Main:DateTimeOriginal": "not a date"}, attached=True
            ),
            "inconclusive",
        )

    def test_size_gate_precedes_exiftool(self):
        with patch("image.tests.heic_study.subprocess.run") as reader:
            with self.assertRaises(ValueError):
                read_tags(bytes(65537))
            reader.assert_not_called()


class HeicRetentionTests(EvidenceViewTestMixin, TestCase):
    def test_incomplete_still_is_preserved_without_a_preview_or_time(self):
        # A file type box alone cannot qualify a picture or any attached metadata.
        self.check_retention(b"\0\0\0\x18ftypheic\0\0\0\0mif1heic")

    def test_jpeg_with_a_heic_suffix_still_gets_a_preview(self):
        self.login("owner")
        item = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Mislabelled JPEG",
            file=SimpleUploadedFile("gate.heic", jpeg_bytes(), "image/heic"),
        )
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "image_metadata",
            [{"kind": "image", "id": str(item.pk)}],
        )
        process_run(run.pk)
        page = self.client.get(self.url("detail", item, "image"))
        self.assertContains(page, "data-image-viewer-viewport")
        self.assertEqual(
            self.client.get(self.url("preview", item, "image")).status_code, 200
        )

    def check_retention(self, original):
        self.login("editor")
        response = self.client.post(
            self.url("create"),
            self.payload(
                "image", file=SimpleUploadedFile("gate.heic", original, "image/heic")
            ),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 201)
        item = ImageEvidence.objects.get(pk=response.json()["id"])
        self.assertEqual(item.sha256, sha256(original).hexdigest())
        self.assertEqual(item.uploaded_by, self.users["editor"])
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "image_metadata",
            [{"kind": "image", "id": str(item.pk)}],
        )
        process_run(run.pk)
        self.login("viewer")
        page = self.client.get(
            self.url("detail", item, "image"), {"view": "gallery", "type": "image"}
        )
        self.assertContains(page, "This image format or profile is unsupported.")
        self.assertNotContains(page, "No embedded metadata was found")
        self.assertContains(page, "Image preview unavailable.")
        self.assertNotContains(page, "data-image-viewer-viewport")
        self.assertContains(
            page,
            f'href="{self.url("download", item, "image")}">Download the original</a>',
        )
        # A check recorded before the reader gained support must not suppress it.
        with patch("image.reader.get_operation") as current:
            current.return_value.version = "later"
            newer = self.client.get(self.url("detail", item, "image"))
            self.assertContains(newer, "data-image-viewer-viewport")
        preview = self.client.get(self.url("preview", item, "image"))
        self.assertEqual(preview.status_code, 422)
        download = self.url("download", item, "image")
        saved = self.client.get(download)
        self.assertEqual(saved["Content-Type"], "application/octet-stream")
        self.assertEqual(b"".join(saved.streaming_content), original)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(download).status_code, 404)
        self.login("outsider")
        self.assertEqual(
            self.client.get(
                self.url("download", item, "image", case=self.other_case)
            ).status_code,
            404,
        )
