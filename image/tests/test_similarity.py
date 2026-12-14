"""Local visual comparison, private citations and publication safeguards."""

import io
import json
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image, ImageDraw

from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.analysis.retries import retry_analysis
from core.analysis.services import start_run
from core.analysis.sources import Source
from core.analysis.worker import process_run
from core.case_search.material import rows
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult, AnalysisRun
from core.parser_contract import valid_region
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from image.analysis.similarity import compare
from image.models import ImageEvidence
from image.tests.similarity_scenes import (
    crop_trials,
    encoded,
    jpeg_recompression,
    scene,
    trials,
)
from image.tests.testing import jpeg_bytes


class ImageSimilarityTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.original, self.variants = trials("circles", 1003)
        self.first = self.image(self.original, "Winter poster")
        self.second = self.image(self.variants["small crop"], "Window detail")
        self.choices = [
            {"kind": "image", "id": str(item.pk)} for item in (self.first, self.second)
        ]

    def image(self, content, title="Comparison", case=None):
        return ImageEvidence.objects.create(
            case=case or self.case,
            uploaded_by=self.users["owner"],
            title=title,
            file=ContentFile(content, name="original.jpg"),
        )

    def compare(self, left, right):
        sources = [Source(str(record.pk), "image", record) for record in (left, right)]
        return compare(sources, {})

    def start(self, role="editor", choices=None):
        return start_run(
            self.users[role],
            self.case.pk,
            "image_similarity",
            self.choices if choices is None else choices,
        )[0]

    def test_exact_and_inconclusive_reviews_keep_sources_without_outlines(self):
        self.login("viewer")
        for content, label, findings in (
            (self.original, "Exact byte match", 1),
            (self.variants["lookalike"], "Image comparison inconclusive", 0),
        ):
            other = self.image(content)
            run = self.start(
                choices=[self.choices[0], {"kind": "image", "id": str(other.pk)}]
            )
            process_run(run.pk)
            run.refresh_from_db()
            self.assertEqual(run.status, "complete", run.error_code)
            self.assertEqual(run.result.findings.count(), findings)
            entry = run.result.data["items"][0]
            self.assertTrue(all("region" not in anchor for anchor in entry["anchors"]))
            if content == self.original:
                self.assertNotIn("Consistent point pairs", entry["values"])
            page = self.client.get(
                reverse("core:analysis:detail", args=[self.case.pk, run.pk])
            )
            self.assertContains(page, label)
            self.assertNotContains(page, "Matching points outlined")
            for original in (self.first, other):
                self.assertContains(page, self.url("detail", original, "image"))
                self.assertContains(page, self.url("preview", original, "image"))

    def test_crop_beats_shared_banner_despite_worse_hash_distance(self):
        results = {}
        for label, content in self.variants.items():
            with self.subTest(label=label):
                entry = self.compare(self.first, self.image(content))["items"][0]
                results[label] = entry["values"]
                if label in ("crop", "small crop", "PNG to JPEG", "resize"):
                    self.assertEqual(entry["label"], "Possible visual reuse")
                    self.assertEqual(len(entry["anchors"]), 2)
                    for anchor in entry["anchors"]:
                        self.assertTrue(valid_region(anchor["region"]))
                        self.assertEqual(anchor["coordinate_space"], "oriented_image")
                else:
                    self.assertEqual(entry["label"], "Image comparison inconclusive")
        distance = "Perceptual hash distance (bits out of 64)"
        self.assertGreater(results["crop"][distance], results["lookalike"][distance])
        self.assertGreater(results["crop"]["Image 2 point coverage (%)"], 35)
        self.assertLess(results["lookalike"]["Image 2 point coverage (%)"], 8)
        self.assertGreater(results["lookalike"]["Consistent point pairs"], 24)
        small = results["small crop"]
        self.assertLess(small["Image 1 point coverage (%)"], 8)
        self.assertGreater(small["Image 2 point coverage (%)"], 16)
        reverse = self.compare(self.second, self.first)["items"][0]
        self.assertEqual(reverse["label"], "Possible visual reuse")
        self.assertEqual(
            reverse["values"]["Image 1 point coverage (%)"],
            small["Image 2 point coverage (%)"],
        )
        left, top, right, bottom = reverse["anchors"][1]["region"]
        self.assertGreaterEqual(left, 220 / 720)
        self.assertGreaterEqual(top, 190 / 480)
        self.assertLessEqual(right, 500 / 720)
        self.assertLessEqual(bottom, 380 / 480)

    def test_shared_heading_or_partial_overlap_can_have_high_correlation(self):
        for kind, seed, variant, reason in (
            ("text", 1068, "shared heading", "lack matching detail"),
            ("rectangles", 1004, "partial overlap", "Only part"),
        ):
            with self.subTest(variant=variant):
                original, variants = crop_trials(kind, seed)
                result = self.compare(
                    self.image(original), self.image(variants[variant])
                )
                item = result["items"][0]
                self.assertEqual(item["label"], "Image comparison inconclusive")
                self.assertIn(reason, item["values"]["Reason"])
                self.assertGreater(item["values"]["Aligned detail correlation"], 0.9)
                for anchor in item["anchors"]:
                    self.assertNotIn("region", anchor)

    def test_enlarged_crop_can_have_more_pixels_than_its_source(self):
        original = scene("lines", 1003)
        enlarged = original.crop((220, 190, 500, 380)).resize((840, 570))
        result = self.compare(
            self.image(encoded(original, "PNG")), self.image(encoded(enlarged))
        )
        item = result["items"][0]
        self.assertEqual(item["label"], "Possible visual reuse")
        values = item["values"]
        self.assertGreater(values["Overlap (% of smaller aligned image)"], 95)
        self.assertGreater(values["Image 2 point coverage (%)"], 30)

    def test_one_flat_quarter_needs_the_same_tone_and_three_detailed_quarters(self):
        poster = scene("circles", 3000)
        corner = (340, 220, 720, 480)
        poster.paste("white", corner)
        original = self.image(encoded(poster, "PNG"))
        for copy in (
            encoded(poster, quality=35),
            encoded(poster.resize((420, 280)), quality=55),
        ):
            item = self.compare(original, self.image(copy))["items"][0]
            self.assertEqual(item["label"], "Possible visual reuse")
            values = item["values"]
            self.assertEqual(values["Quarters with measured detail"], 3)
            self.assertEqual(values["Quarters with matching flat tones"], 1)
            self.assertLess(values["Lowest quarter detail correlation"], 1)

        marked = poster.copy()
        ImageDraw.Draw(marked).text((500, 350), "ID", fill="black")
        dark = poster.copy()
        dark.paste("black", corner)
        half = poster.copy()
        half.paste("white", (0, 220, 720, 480))
        for source, copy, measured, flat in (
            (original, marked, 3, 0),
            (original, dark, 3, 0),
            (self.image(encoded(half, "PNG")), half, 2, 2),
        ):
            other = self.image(encoded(copy, quality=35))
            item = self.compare(source, other)["items"][0]
            self.assertEqual(item["label"], "Image comparison inconclusive")
            values = item["values"]
            self.assertGreater(values["Aligned detail correlation"], 0.9)
            self.assertEqual(values["Quarters with measured detail"], measured)
            self.assertEqual(values["Quarters with matching flat tones"], flat)
            self.assertTrue(all("region" not in anchor for anchor in item["anchors"]))

    def test_recompressed_jpeg_is_a_visual_candidate(self):
        original, variants = jpeg_recompression("circles", 1003)
        copy = variants["JPEG recompression"]
        self.assertNotEqual(original, copy)
        entry = self.compare(self.image(original), self.image(copy))["items"][0]
        self.assertEqual(entry["label"], "Possible visual reuse")
        for side in ("Image 1", "Image 2"):
            self.assertEqual(entry["values"][side]["Decoded format"], "JPEG")

    def test_shared_frame_without_shared_content_does_not_count(self):
        original, variants = trials("frame", 1003)
        result = self.compare(self.image(original), self.image(variants["lookalike"]))
        item = result["items"][0]
        self.assertEqual(item["label"], "Image comparison inconclusive")
        self.assertGreater(item["values"]["Image 1 point coverage (%)"], 8)
        self.assertLess(item["values"]["Aligned detail correlation"], 0.9)

    def test_exact_orientation_and_limited_inputs(self):
        original = scene().transpose(Image.Transpose.ROTATE_90)
        stream = io.BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        original.save(stream, format="PNG", exif=exif)
        result = self.compare(self.image(stream.getvalue()), self.second)
        self.assertEqual(result["items"][0]["label"], "Possible visual reuse")
        for size in ((1, 1), (720, 480)):
            blank = self.image(encoded(Image.new("RGB", size, "white")))
            item = self.compare(blank, self.first)["items"][0]
            self.assertEqual(item["label"], "Image comparison inconclusive")
            self.assertEqual(item["values"]["Consistent point pairs"], 0)
        multiple = self.image(jpeg_bytes(multiple_pictures=True))
        partial = self.compare(self.first, multiple)
        self.assertEqual(partial["outcome"], "partial")
        self.assertIn("primary picture", partial["warnings"][0])
        unknown = self.compare(self.first, self.image(b"<svg/>"))
        self.assertEqual(unknown["outcome"], "unsupported")
        with self.assertRaisesMessage(AnalysisError, "malformed_input"):
            self.compare(self.first, self.image(b"\xff\xd8\xfftruncated"))

    def test_pair_selection_stays_local_bounded_and_case_scoped(self):
        a, b = self.choices
        for choices in (
            [],
            [a],
            [a, a],
            [a, b] * 250,
            [a, b | {"result_id": str(uuid4())}],
        ):
            with self.assertRaises(ValidationError):
                self.start(choices=choices)
        with (
            self.settings(
                PANDECT_ANALYSIS_MAX_BYTES=self.first.byte_size
                + self.second.byte_size
                - 1
            ),
            self.assertRaisesMessage(ValidationError, "together exceed"),
        ):
            self.start()
        for role in ("viewer", "outsider"):
            with self.assertRaises((PermissionDenied, Http404)):
                self.start(role)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        foreign = self.image(self.original, "Other case image", case=self.other_case)
        with self.assertRaises(Http404):
            self.start(choices=[a, b | {"id": str(foreign.pk)}])
        self.login("editor")
        form = reverse("core:analysis:create", args=[self.case.pk])
        with patch("core.case_search.hosted.hits") as search:
            response = self.client.get(
                form, {"operation": "image_similarity", "q": "window"}
            )
            search.assert_not_called()
        self.assertNotContains(response, foreign.title)
        self.assertNotContains(response, "Search case evidence")
        self.assertFalse(AnalysisRun.objects.exists())

    @override_settings(PANDECT_AIRGAP=True)
    def test_saved_pair_cites_both_originals_and_stays_out_of_hosted_search(self):
        run = self.start()
        self.assertFalse(run.external_processing)
        with (
            patch("core.analysis.gateway.GatewayClient.request") as gateway,
            patch("core.case_search.indexing.changed") as index,
        ):
            process_run(run.pk)
        gateway.assert_not_called()
        index.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        self.assertEqual(process_run(run.pk), "complete")
        result = run.result
        self.assertEqual(result.provenance["source_inputs"], run.inputs)
        self.assertEqual(result.provenance["method_version"], "2")
        self.assertEqual(result.findings.count(), 1)
        self.assertFalse(result.passages.exists())
        self.assertFalse(rows(self.case, "report", "").filter(pk=result.pk).exists())
        self.assertFalse(rows(self.case, "finding", "").filter(result=result).exists())
        args = [self.case.pk, run.pk]
        detail = reverse("core:analysis:detail", args=args)
        download = reverse("core:analysis:download", args=args)
        self.login("viewer")
        page = self.client.get(detail)
        self.assertContains(page, "Possible visual reuse")
        self.assertContains(page, "OpenCV")
        saved = self.client.get(download)
        self.assertIn("no-store", saved["Cache-Control"])
        self.assertEqual(json.loads(saved.content)["result"], result.data)
        protected = [detail, download]
        for image, content in (
            (self.first, self.original),
            (self.second, self.variants["small crop"]),
        ):
            self.assertContains(page, image.sha256)
            self.assertContains(page, self.url("detail", image, "image"))
            preview = self.url("preview", image, "image")
            protected.append(preview)
            self.assertContains(page, preview)
            self.assertIn("no-store", self.client.get(preview)["Cache-Control"])
            with image.file.open("rb") as original:
                self.assertEqual(original.read(), content)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for role in ("viewer", "outsider"):
            self.login(role)
            for url in protected:
                self.assertEqual(self.client.get(url).status_code, 404)
        self.login("owner")
        set_evidence_archive(
            self.users["owner"], self.case.pk, "image", self.second.pk, archived=True
        )
        self.assertContains(self.client.get(detail), "Result withheld")
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_revocation_before_work_and_during_analysis_blocks_publication(self):
        before, during = self.start(), self.start()

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return run_parser(*args, **kwargs)

        with patch(
            "image.analysis.similarity.run_parser", side_effect=revoke
        ) as parser:
            self.assertEqual(process_run(during.pk), "access_removed")
            self.assertEqual(process_run(before.pk), "access_removed")
            parser.assert_called_once()
        self.assertFalse(AnalysisResult.objects.exists())

    def test_recovery_and_stale_versions(self):
        interrupted = self.start()
        with patch(
            "image.analysis.similarity.run_parser",
            side_effect=AnalysisError("parser_timeout"),
        ):
            self.assertEqual(process_run(interrupted.pk), "parser_timeout")
        self.assertFalse(AnalysisResult.objects.exists())
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, interrupted.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(retry.inputs, interrupted.inputs)
        process_run(retry.pk)
        self.assertEqual(
            retry.result.data["items"][0]["label"], "Possible visual reuse"
        )
        stale = self.start()
        stale.inputs[1]["sha256"] = "a" * 64
        AnalysisRun.objects.filter(pk=stale.pk).update(inputs=stale.inputs)
        version = self.start()
        AnalysisRun.objects.filter(pk=version.pk).update(method_version="1")
        with patch("image.analysis.similarity.run_parser") as parser:
            self.assertEqual(process_run(stale.pk), "source_changed")
            self.assertEqual(process_run(version.pk), "processing_version_unavailable")
            parser.assert_not_called()
