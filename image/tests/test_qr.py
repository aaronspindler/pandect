"""Synthetic QR-only labels, source rectangles and private saved review."""

import base64
import hashlib
import json
from unittest.mock import patch
from uuid import uuid4

import cv2
import numpy as np
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape

from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.analysis.retries import retry_analysis
from core.analysis.services import start_run
from core.analysis.tests.testing import file_source
from core.analysis.worker import process_run
from core.case_search.material import rows
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisArtifact, AnalysisResult, AnalysisRun
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from image.analysis.qr import qr_codes
from image.analysis.qr_parser import MAX_REGIONS
from image.models import ImageEvidence
from image.tests.testing import jpeg_bytes, qr_image, qr_label


class QRParserTests(SimpleTestCase):
    def check_labels(self, original, expected):
        source = file_source(original, "image")
        result = qr_codes([source], {})
        self.assertEqual(result["outcome"], "complete")
        self.assertEqual(source.item.file.storage.content, original)
        self.assertEqual(result["metrics"]["Input SHA-256"], source.item.sha256)
        (preview,) = result["artifacts"]
        self.assertEqual(
            hashlib.sha256(base64.b64decode(preview["data_base64"])).hexdigest(),
            result["metrics"]["Prepared JPEG SHA-256"],
        )
        self.assertLessEqual(max(preview["width"], preview["height"]), 1024)
        for item, (value, box) in zip(result["items"], expected, strict=True):
            self.assertEqual(item["text"], value)
            self.assertEqual(item["values"]["Symbology"], "QR Code")
            (anchor,) = item["anchors"]
            self.assertEqual(anchor["source_id"], source.id)
            self.assertEqual(anchor["coordinate_space"], "original_unoriented_pixels")
            for actual, wanted in zip(anchor["region"], box, strict=True):
                self.assertAlmostEqual(actual, wanted, delta=0.01)
            spans = item["values"][
                "Candidate spans in decoded text (zero-based, end excluded)"
            ]
            self.assertEqual(value[spans[0]["Start"] : spans[0]["End"]], value)

    def test_clear_rotated_large_and_paired_labels_match_their_observed_regions(self):
        tag = qr_label()
        expected = [("EXHIBIT-042", (4 / 29, 4 / 29, 25 / 29, 25 / 29))]
        for pixels in (
            tag,
            np.rot90(tag),
            np.kron(tag, np.ones((11, 11), dtype=np.uint8)),
        ):
            self.check_labels(qr_image(pixels), expected)
        self.check_labels(
            qr_image(np.column_stack((tag, qr_label("EXHIBIT-091")))),
            [
                ("EXHIBIT-042", (4 / 58, 4 / 29, 25 / 58, 25 / 29)),
                ("EXHIBIT-091", (33 / 58, 4 / 29, 54 / 58, 25 / 29)),
            ],
        )

    def test_decoded_cve_is_one_identifier_without_a_phone(self):
        original = qr_image(qr_label("CVE-2099-00000"))
        result = qr_codes([file_source(original, "image")], {})
        (item,) = result["items"]
        self.assertEqual(
            item["values"][
                "Candidate spans in decoded text (zero-based, end excluded)"
            ],
            [
                {
                    "Type": "Identifier candidate",
                    "Start": 0,
                    "End": 14,
                    "Method": "entity-rules-v6",
                }
            ],
        )

    def test_simulated_camera_perspective_blur_and_jpeg_compression(self):
        tag = qr_label()
        side = len(tag)
        warp = cv2.getPerspectiveTransform(
            np.float32([(0, 0), (side, 0), (side, side), (0, side)]),
            np.float32([(92, 34), (318, 58), (281, 282), (49, 268)]),
        )
        photo = cv2.warpPerspective(tag, warp, (410, 320), borderValue=190)
        photo = cv2.GaussianBlur(photo, (5, 5), 0.8)
        corners = cv2.perspectiveTransform(
            np.float32([[(32, 32), (200, 32), (200, 200), (32, 200)]]), warp
        )[0] / [410, 320]
        self.check_labels(
            qr_image(photo, "JPEG"),
            [("EXHIBIT-042", (*corners.min(axis=0), *corners.max(axis=0)))],
        )

    def test_unicode_is_literal_but_blank_and_control_values_are_visible_in_hex(self):
        texts = ("ΔΟΚΙΜΗ", "hello\r\nworld", "   ")
        pixels = np.column_stack([qr_label(text) for text in texts])
        result = qr_codes([file_source(qr_image(pixels), "image")], {})
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(result["items"][0]["text"], texts[0])
        for item, text in zip(result["items"][1:], texts[1:], strict=True):
            self.assertIn("hex", item["values"]["Status"])
            self.assertEqual(bytes.fromhex(item["text"]), text.encode())

    def test_undecodable_neighbor_does_not_steal_a_value(self):
        damaged = qr_label()
        damaged[94:138, 94:138] = 255
        original = qr_image(np.column_stack((damaged, qr_label("EXHIBIT-091"))))
        result = qr_codes([file_source(original, "image")], {})
        self.assertEqual(result["outcome"], "partial")
        left, right = result["items"]
        self.assertEqual(left["text"], "")
        self.assertIn("No value", left["values"]["Status"])
        self.assertEqual(right["text"], "EXHIBIT-091")
        self.assertGreater(right["anchors"][0]["region"][0], 0.5)

    def test_empty_unsupported_omitted_and_crowded_inputs(self):
        for content, outcome in (
            (qr_image(np.full_like(qr_label(), 255)), "empty"),
            (qr_image(qr_label(), "GIF"), "unsupported"),
            (jpeg_bytes(multiple_pictures=True), "partial"),
        ):
            result = qr_codes([file_source(content, "image")], {})
            self.assertEqual(result["outcome"], outcome)
            self.assertNotIn("artifacts", result)
        crowded = qr_image(np.tile(qr_label(), (3, 3)))
        limited = qr_codes([file_source(crowded, "image")], {})
        self.assertEqual(limited["outcome"], "partial")
        self.assertEqual(len(limited["items"]), MAX_REGIONS)
        self.assertIn("8 of 9", limited["warnings"][0])


class QRReviewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.payloads = ['<script>alert("qr")</script>', "https://e.invalid/x?a=b&c=2"]
        self.original = qr_image(
            np.column_stack([qr_label(text) for text in self.payloads])
        )
        self.image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Exhibit labels",
            file=ContentFile(self.original, name="tags.png"),
        )
        self.choice = {"kind": "image", "id": str(self.image.pk)}

    def start(self, role="editor"):
        return start_run(self.users[role], self.case.pk, "qr_codes", [self.choice])[0]

    @override_settings(PANDECT_AIRGAP=True)
    def test_local_only_literal_payloads_and_private_sources(self):
        run = self.start()
        self.assertEqual(run.method_version, "2")
        self.assertFalse(run.external_processing)
        with (
            patch("core.analysis.gateway.GatewayClient.request") as gateway,
            patch("core.case_search.indexing.changed") as send,
        ):
            process_run(run.pk)
        gateway.assert_not_called()
        send.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        self.assertEqual(process_run(run.pk), "complete")
        self.assertFalse(run.result.findings.exists())
        self.assertFalse(run.result.passages.exists())
        self.assertFalse(
            rows(self.case, "report", "").filter(pk=run.result.pk).exists()
        )
        self.assertEqual(run.result.provenance["source_inputs"], run.inputs)
        preview = run.result.artifacts.get()
        args = [self.case.pk, run.pk]
        detail = reverse("core:analysis:detail", args=args)
        artifact = reverse("core:analysis:artifact", args=[*args, preview.pk])
        download = reverse("core:analysis:download", args=args)
        self.login("viewer")
        response = self.client.get(detail)
        for index, text in enumerate(self.payloads, 1):
            self.assertContains(response, escape(text))
            self.assertNotContains(response, f'href="{escape(text)}"')
            target = response.context["items"][index - 1]["url"]
            focused = self.client.get(target)
            self.assertContains(focused, "Source image with the QR region marked")
            self.assertContains(focused, artifact)
            self.assertContains(focused, self.url("detail", self.image, "image"))
            self.assertContains(focused, escape(text))
            self.assertNotContains(focused, escape(self.payloads[2 - index]))
        self.assertNotContains(response, self.payloads[0])
        saved = json.loads(self.client.get(download).content)
        self.assertEqual(
            [item["text"] for item in saved["result"]["items"]], self.payloads
        )
        response = self.client.get(artifact)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(hashlib.sha256(response.content).hexdigest(), preview.sha256)
        with self.image.file.open("rb") as original:
            self.assertEqual(original.read(), self.original)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for role in ("viewer", "outsider"):
            self.login(role)
            for url in (detail, artifact, download):
                self.assertEqual(self.client.get(url).status_code, 404)
        self.login("owner")
        set_evidence_archive(
            self.users["owner"], self.case.pk, "image", self.image.pk, archived=True
        )
        for url in (artifact, download):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotContains(self.client.get(detail), escape(self.payloads[0]))

    def test_binary_nul_and_control_bytes_survive_postgresql_without_truncation(self):
        parsed = run_parser("qr_codes", self.original)
        values = [b"one\x00two\n", b"\xff\xfe"]
        for row, data in zip(parsed["regions"], values, strict=True):
            row["hex"] = data.hex()
        run = self.start()
        with patch("image.analysis.qr.run_parser", return_value=parsed):
            process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "partial")
        for item, data in zip(run.result.data["items"], values, strict=True):
            self.assertEqual(bytes.fromhex(item["text"]), data)
            self.assertIn("hex", item["values"]["Status"])

    def test_one_current_original_with_current_edit_access_is_required(self):
        for role in ("viewer", "outsider"):
            with self.assertRaises((PermissionDenied, Http404)):
                self.start(role)
        for choices in (
            [],
            [self.choice] * 500,
            [self.choice | {"result_id": str(uuid4())}],
        ):
            with self.assertRaises(ValidationError):
                start_run(self.users["owner"], self.case.pk, "qr_codes", choices)
        with self.assertRaises((Http404, ValidationError, AnalysisError)):
            start_run(
                self.users["outsider"], self.other_case.pk, "qr_codes", [self.choice]
            )
        queued = self.start()
        processing = self.start()

        def revoke(*args):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return run_parser(*args)

        with patch("image.analysis.qr.run_parser", side_effect=revoke) as parser:
            self.assertEqual(process_run(processing.pk), "access_removed")
            self.assertEqual(process_run(queued.pk), "access_removed")
            parser.assert_called_once()
        self.assertFalse(AnalysisResult.objects.exists())
        self.assertFalse(AnalysisArtifact.objects.exists())

    def test_interrupted_attempt_retries_and_stale_input_stops_work(self):
        run = self.start()
        with patch(
            "image.analysis.qr.run_parser", side_effect=AnalysisError("parser_timeout")
        ):
            self.assertEqual(process_run(run.pk), "parser_timeout")
        self.assertFalse(AnalysisResult.objects.exists())
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, run.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(retry.inputs, run.inputs)
        process_run(retry.pk)
        self.assertEqual(retry.result.artifacts.count(), 1)
        stale = self.start("owner")
        AnalysisRun.objects.filter(pk=stale.pk).update(
            inputs=[stale.inputs[0] | {"sha256": "a" * 64}]
        )
        with patch("image.analysis.qr.run_parser") as parser:
            self.assertEqual(process_run(stale.pk), "source_changed")
            parser.assert_not_called()
