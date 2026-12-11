import hashlib
import io
import struct
import zlib
from threading import BoundedSemaphore
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.analysis.services import start_run
from core.analysis.tests.test_openai_gateway import OPENAI
from core.analysis.tests.testing import external_grant_kwargs
from core.analysis.worker import process_run
from core.case_search.tests.fixtures import indexed
from core.models import AnalysisResult, AnalysisRun
from core.parsers import MAX_BYTES
from core.tests.testing import EvidenceViewTestMixin
from image.models import ImageEvidence
from image.tests.testing import jpeg_bytes


def image_bytes(format="PNG", size=(80, 50), **options):
    buffer = io.BytesIO()
    with Image.new("RGB", size, "#336699") as image:
        image.save(buffer, format=format, **options)
    return buffer.getvalue()


class ImagePreviewTests(EvidenceViewTestMixin, TestCase):
    def image(self, content=None, **values):
        return ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Harbour photograph",
            file=SimpleUploadedFile(
                "source.bin",
                image_bytes() if content is None else content,
                content_type="text/html",
            ),
            **values,
        )

    def test_current_case_members_can_preview_even_when_archived(self):
        item = self.image()
        self.login("owner")
        self.client.post(self.url("archive", item, kind="image"))
        for role in ("owner", "editor", "viewer"):
            with self.subTest(role=role):
                self.login(role)
                response = self.client.get(self.url("preview", item, kind="image"))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "image/jpeg")
                self.assertTrue(response["Content-Disposition"].startswith("inline;"))
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                self.assertIn("private", response["Cache-Control"])
                self.assertIn("no-store", response["Cache-Control"])
                with Image.open(io.BytesIO(response.content)) as preview:
                    self.assertEqual(preview.size, (80, 50))
                detail = self.client.get(self.url("detail", item, kind="image"))
                self.assertContains(detail, self.url("preview", item, kind="image"))
                self.assertContains(detail, 'alt="Image preview of Harbour photograph"')
                self.assertNotContains(detail, item.file.name)

    def test_preview_rechecks_authentication_verification_and_revoked_access(self):
        item = self.image()
        url = self.url("preview", item, kind="image")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.login("viewer")
        self.assertEqual(self.client.get(url).status_code, 200)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("owner")
        EmailAddress.objects.filter(user=self.users["owner"]).update(verified=False)
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_busy_preview_defers_before_opening_original_and_can_be_retried(self):
        item = self.image()
        self.login("viewer")
        url = self.url("preview", item, kind="image")
        with (
            patch("core.parsers.PREVIEW_WAITERS", BoundedSemaphore(0)),
            patch("image.previews.read_source") as read,
        ):
            response = self.client.get(url)
            self.assertContains(response, "Preview is busy", status_code=503)
            self.assertIn("no-store", response["Cache-Control"])
            read.assert_not_called()
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_preview_rejects_outsiders_cross_case_ids_other_kinds_and_writes(self):
        item = self.image()
        self.login("outsider")
        self.assertEqual(
            self.client.get(self.url("preview", item, kind="image")).status_code, 404
        )
        self.login("owner")
        with patch("image.previews.run_parser") as parser:
            self.assertEqual(
                self.client.get(
                    self.url("preview", item, kind="image", case=self.other_case)
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.get(
                    self.url("preview", self.text(), kind="text")
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.post(self.url("preview", item, kind="image")).status_code,
                405,
            )
            parser.assert_not_called()

    def test_jpeg_is_oriented_resized_and_stripped_without_changing_original(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[315] = "Synthetic author"
        original = image_bytes("JPEG", size=(2400, 1200), exif=exif)
        item = self.image(original)
        self.login("owner")
        response = self.client.get(self.url("preview", item, kind="image"))
        self.assertEqual(response.status_code, 200)
        with Image.open(io.BytesIO(response.content)) as preview:
            self.assertEqual(preview.size, (1024, 2048))
            self.assertFalse(preview.getexif())
        item.refresh_from_db()
        thumbnail = self.client.get(
            self.url("preview", item, kind="image"), {"size": "thumbnail"}
        )
        self.assertIn("no-store", thumbnail["Cache-Control"])
        with Image.open(io.BytesIO(thumbnail.content)) as small:
            self.assertEqual(small.size, (160, 320))
            self.assertFalse(small.getexif())
        self.assertEqual(item.sha256, hashlib.sha256(original).hexdigest())
        download = self.client.get(self.url("download", item, kind="image"))
        self.assertEqual(b"".join(download.streaming_content), original)
        self.assertTrue(download["Content-Disposition"].startswith("attachment;"))

    def test_gallery_pages_contain_only_case_images_and_retain_selection(self):
        first = self.image()
        for _ in range(25):
            self.image()
        self.text()
        self.enterContext(
            indexed(
                self.case,
                [
                    ("original", "image", key)
                    for key in ImageEvidence.objects.filter(case=self.case).values_list(
                        "pk", flat=True
                    )
                ],
            )
        )
        self.login("viewer")
        filters = {
            "type": "image",
            "view": "gallery",
            "page": 2,
            "q": "harbour",
            "state": "all",
        }
        gallery = self.client.get(self.url("list"), filters | {"ignored": "discard"})
        self.assertContains(gallery, "<h1>Images</h1>")
        self.assertContains(gallery, "size=thumbnail", count=1)
        self.assertNotContains(gallery, "Add image")
        self.assertNotContains(gallery, "Interview notes")
        self.assertContains(
            gallery,
            'href="?type=image&amp;view=gallery&amp;page=1&amp;q=harbour&amp;state=all"',
        )
        self.assertEqual(gallery.context["rows"][0]["id"], first.pk)
        reader = self.client.get(gallery.context["rows"][0]["url"])
        self.assertContains(reader, "Back to images")
        returned = self.client.get(reader.context["list_url"])
        self.assertContains(returned, "26 images")
        self.assertContains(returned, "Previous images")
        self.assertEqual(returned.context["page_obj"].number, 2)
        self.assertEqual(returned.context["query"], "harbour")
        self.login("outsider")
        self.assertEqual(self.client.get(self.url("list"), filters).status_code, 404)
        self.assertEqual(
            self.client.get(
                self.url("preview", first, kind="image"), {"size": "thumbnail"}
            ).status_code,
            404,
        )

    def test_images_reader_shows_only_exact_saved_metadata_including_when_archived(
        self,
    ):
        exif = Image.Exif()
        exif[271] = "Field Camera"
        exif[272] = "<Test Model>"
        exif[306] = "2026:11:12 12:34:56"
        selected = self.image(image_bytes("JPEG", size=(2200, 50), exif=exif))
        exif[271], exif[272] = "Other Camera", "Other Model"
        sibling = self.image(image_bytes("JPEG", exif=exif))
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "image_metadata",
            [{"kind": "image", "id": str(photo.pk)} for photo in (selected, sibling)],
        )
        process_run(run.pk)
        url = self.url("detail", selected, kind="image")
        params = {"type": "image", "view": "gallery"}
        self.login("editor")
        extract = reverse("phone:screenshot_import_retained", args=[self.case.pk])
        self.assertContains(
            self.client.get(url, params), f"{extract}?image={selected.pk}"
        )
        self.login("viewer")
        self.assertNotContains(self.client.get(url, params), "Extract messages")
        self.login("owner")
        self.client.post(self.url("archive", selected, kind="image"))
        params["state"] = "archived"
        self.assertNotContains(self.client.get(url, params), "Extract messages")
        self.login("viewer")
        run_count = AnalysisRun.objects.count()

        detail = self.client.get(url, params)
        self.assertContains(detail, "Image metadata")
        self.assertContains(detail, "Archived image")
        self.assertContains(detail, "Field Camera &lt;Test Model&gt;")
        self.assertContains(detail, "Modification time")
        self.assertNotContains(detail, "Capture time")
        self.assertContains(detail, "Time zone missing")
        self.assertContains(detail, "Resized preview")
        self.assertNotContains(detail, "Other Camera")
        self.assertNotContains(detail, "Extract messages")
        self.assertEqual(AnalysisRun.objects.count(), run_count)
        self.assertContains(detail, 'id="rail-coreevidencelist"')
        self.assertEqual(detail.context["nav_section"], "images")
        self.assertEqual(self.client.get(url).context["nav_section"], "evidence")

        # Simulate a version 3 result which called the modification time a capture.
        result = AnalysisResult.objects.get(run=run)
        values = result.data["items"][0]["values"]
        values["Capture time raw"] = values.pop("Modification time raw")
        values["Capture time candidate"] = "2026-11-12T12:34:56"
        AnalysisResult.objects.filter(pk=result.pk).update(data=result.data)
        legacy = self.client.get(url, params)
        self.assertContains(legacy, "Legacy EXIF time")
        self.assertNotContains(legacy, "Capture time")
        inputs = run.inputs
        inputs[0]["sha256"] = "0" * 64
        AnalysisRun.objects.filter(pk=run.pk).update(inputs=inputs)
        self.assertContains(
            self.client.get(url, params), "No saved metadata check for this image."
        )
        self.login("outsider")
        self.assertEqual(self.client.get(url, params).status_code, 404)

    def test_images_reader_distinguishes_pending_absent_and_unsupported_metadata(self):
        empty = self.image()
        unsupported = self.image(b"Unsupported")
        multiple = self.image(jpeg_bytes(multiple_pictures=True))
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "image_metadata",
            [
                {"kind": "image", "id": str(photo.pk)}
                for photo in (empty, unsupported, multiple)
            ],
        )
        self.login("viewer")
        params = {"type": "image", "view": "gallery"}
        url = self.url("detail", empty, kind="image")
        pending = self.client.get(url, params)
        self.assertContains(pending, "A metadata check is pending.")
        self.assertNotContains(pending, "No embedded metadata was found")

        process_run(run.pk)
        self.assertContains(
            self.client.get(url, params),
            "No embedded metadata was found in the inspected image.",
        )
        self.assertContains(
            self.client.get(self.url("detail", unsupported, kind="image"), params),
            "This image format or profile is unsupported.",
        )
        self.assertContains(
            self.client.get(self.url("detail", multiple, kind="image"), params),
            "Primary image (1 of 2)",
        )

    @override_settings(PANDECT_AI_GATEWAY=OPENAI)
    def test_ocr_entry_from_evidence_history_loads_only_its_image(self):
        first, second = self.image(), self.image(image_bytes(size=(90, 60)))
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "ocr",
            [{"kind": "image", "id": str(photo.pk)} for photo in (first, second)],
            **external_grant_kwargs(self.case, "ocr"),
        )
        with patch(
            "core.analysis.gateway.GatewayClient.read_image",
            side_effect=[("First reading", False), ("Second reading", False)],
        ):
            process_run(run.pk)
        artifacts = {
            str(artifact.source_id): reverse(
                "core:analysis:artifact", args=[self.case.pk, run.pk, artifact.pk]
            )
            for artifact in run.result.artifacts.all()
        }
        self.login("viewer")
        url = self.url("detail", first, kind="image")
        detail = self.client.get(url)
        self.assertFalse(detail.context["findings_page"])
        self.assertContains(detail, "Analysis history")
        self.assertNotContains(detail, "Second reading")
        self.assertNotContains(detail, artifacts[run.inputs[0]["id"]])
        history_url = detail.context["analysis_page_obj"][0].history_url
        results = self.client.get(history_url)
        self.assertContains(results, "Second reading")
        entry = next(item for item in results.context["items"] if item["index"] == 0)
        expanded = self.client.get(entry["url"])
        self.assertContains(expanded, "First reading")
        self.assertNotContains(expanded, "Second reading")
        self.assertContains(expanded, artifacts[run.inputs[0]["id"]])
        self.assertNotContains(expanded, artifacts[run.inputs[1]["id"]])

    def test_transparency_is_flattened_onto_white(self):
        buffer = io.BytesIO()
        with Image.new("RGBA", (8, 8), (255, 0, 0, 0)) as image:
            image.save(buffer, format="PNG")
        item = self.image(buffer.getvalue())
        self.login("viewer")
        response = self.client.get(self.url("preview", item, kind="image"))
        with Image.open(io.BytesIO(response.content)) as preview:
            self.assertEqual(preview.mode, "RGB")
            self.assertEqual(preview.getpixel((0, 0)), (255, 255, 255))

    def test_iphone_jpeg_exports_preview_without_changing_originals(self):
        self.login("owner")
        for content, size, preview_size in (
            (jpeg_bytes(size=(8064, 6048)), (8064, 6048), (2048, 1536)),
            (jpeg_bytes(multiple_pictures=True), (1000, 240), (1000, 240)),
        ):
            with self.subTest(size=size):
                response = self.client.post(
                    self.url("create"),
                    self.payload(
                        "image",
                        file=SimpleUploadedFile(
                            "iphone-export.jpeg", content, "image/jpeg"
                        ),
                    ),
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(response.status_code, 201)
                item = ImageEvidence.objects.get(pk=response.json()["id"])
                preview = self.client.get(self.url("preview", item, kind="image"))
                self.assertEqual(preview.status_code, 200)
                with Image.open(io.BytesIO(preview.content)) as decoded:
                    self.assertEqual(decoded.size, preview_size)
                    self.assertEqual(decoded.format, "JPEG")
                download = self.client.get(self.url("download", item, kind="image"))
                self.assertEqual(b"".join(download.streaming_content), content)
                self.assertEqual(item.sha256, hashlib.sha256(content).hexdigest())

    def test_unsupported_active_malformed_and_animated_content_is_never_embedded(self):
        animated = io.BytesIO()
        with Image.new("RGB", (8, 8), "red") as first:
            with Image.new("RGB", (8, 8), "blue") as second:
                first.save(
                    animated, format="PNG", save_all=True, append_images=[second]
                )
        self.login("owner")
        for content in (
            b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>',
            b"<html><script>alert(1)</script></html>",
            b"\x89PNG\r\n\x1a\ninvalid",
            animated.getvalue(),
        ):
            with self.subTest(content=content[:20]):
                item = self.image(content)
                response = self.client.get(self.url("preview", item, kind="image"))
                self.assertEqual(response.status_code, 422)
                self.assertTrue(response["Content-Type"].startswith("text/plain"))
                self.assertIn("no-store", response["Cache-Control"])
                self.assertNotIn(content, response.content)
                self.assertContains(
                    self.client.get(self.url("detail", item, kind="image")),
                    self.url("download", item, kind="image"),
                )

    def test_oversized_source_is_rejected_before_reading_or_decoding(self):
        item = self.image()
        ImageEvidence.objects.filter(pk=item.pk).update(byte_size=MAX_BYTES + 1)
        self.login("owner")
        with patch("image.previews.run_parser") as parser:
            response = self.client.get(self.url("preview", item, kind="image"))
            self.assertEqual(response.status_code, 422)
            parser.assert_not_called()

    def test_pixel_limit_is_checked_before_decoding_pixels(self):
        content = image_bytes()
        header = struct.pack(">II", 10001, 5000) + content[24:29]
        checksum = struct.pack(">I", zlib.crc32(b"IHDR" + header))
        item = self.image(content[:16] + header + checksum + content[33:])
        self.login("owner")
        self.assertEqual(
            self.client.get(self.url("preview", item, kind="image")).status_code, 422
        )

    def test_changed_or_missing_source_and_parser_failure_keep_safe_fallback(self):
        item = self.image()
        self.login("owner")
        url = self.url("preview", item, kind="image")
        with patch(
            "image.previews.run_parser",
            side_effect=AnalysisError("parser_timeout"),
        ):
            self.assertEqual(self.client.get(url).status_code, 422)
        with item.file.storage.open(item.file.name, "wb") as stream:
            original = image_bytes()
            stream.write(original[:-1] + bytes([original[-1] ^ 1]))
        with patch("image.previews.run_parser") as parser:
            self.assertEqual(self.client.get(url).status_code, 422)
            parser.assert_not_called()
        item.file.storage.delete(item.file.name)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(str(self.media_root), response.content.decode())
        self.assertTrue(ImageEvidence.objects.filter(pk=item.pk).exists())
