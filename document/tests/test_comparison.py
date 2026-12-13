"""Source-anchored differences on generated PDFs and retained text."""

import json
from collections import Counter
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db.models import F
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.catalogue import raw_finding_item, resolved_findings
from core.analysis.errors import AnalysisError
from core.analysis.important import finding_target, has_available_citations
from core.analysis.retries import retry_analysis
from core.analysis.services import start_run
from core.analysis.source_resolution import resolve_inputs
from core.analysis.sources import Source
from core.analysis.tests.testing import mock_worker_operation
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.evidence_chat import corpus
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.analysis.comparison import compare
from document.models import DocumentEvidence
from document.tests.test_analysis import pdf_bytes
from text.analysis.deterministic import copied_text


def extract(case, title, *pages, content=None):
    original = DocumentEvidence.objects.create(
        case=case,
        uploaded_by=case.owner,
        title=title,
        file=ContentFile(content or pdf_bytes(*pages), name="statement.pdf"),
    )
    choice = {"kind": "document", "id": str(original.pk)}
    run, _ = start_run(case.owner, case.pk, "native_text", [choice])
    process_run(run.pk)
    return original, choice | {"result_id": str(run.result.pk)}


def compare_pages(a, b):
    sources = [
        Source(
            id=side,
            kind="document",
            item=None,
            derived_result_id=side,
            extracted_text=text,
            segments=(
                {
                    "start": 0,
                    "end": len(text),
                    "finding_index": 0,
                    "anchors": [{"page": 1}],
                },
            ),
        )
        for side, text in (("a", a), ("b", b))
    ]
    return compare(sources, {})


class PassageComparisonTests(SimpleTestCase):
    def test_unrelated_passages_and_competing_edits_do_not_imply_a_revision(self):
        for a, b in (
            ("Sail north past the green buoy.", "Store this receipt for tax purposes."),
            (
                "The crew opened the south gate at 8.",
                "The crew opened the south gate at 7. "
                "The crew opened the south gate at 9.",
            ),
        ):
            with self.subTest(a=a):
                result = compare_pages(a, b)
                self.assertEqual(result["outcome"], "empty")
                self.assertEqual(result["items"], [])
                self.assertEqual(result["metrics"]["Paired passages"], 0)

    def test_insertions_do_not_move_following_passages_or_hide_punctuation(self):
        result = compare_pages(
            "Charge was $5. Second statement.",
            "New heading.\nCharge was -$5. Second statement.",
        )
        self.assertEqual(result["metrics"]["Reordered passages"], 0)
        self.assertEqual(result["metrics"]["Unmatched in B"], 1)
        self.assertEqual(
            result["items"][0]["values"],
            {"Text in A": "Charge was $5.", "Text in B": "Charge was -$5."},
        )

    def test_full_candidate_grid_and_over_budget_abstention(self):
        left = ("bay " * 19 + "east. ") * 250
        right = ("dock " * 19 + "west. ") * 250
        result = compare_pages(left, right)
        self.assertEqual(result["outcome"], "empty")
        self.assertEqual(result["metrics"]["Unmatched in A"], 250)
        for over in ("Extra. " + "Row. " * 250, "word " * 5001):
            with patch("document.analysis.comparison._matches") as match:
                result = compare_pages(over, right)
            match.assert_not_called()
            self.assertEqual(result["outcome"], "insufficient")
            self.assertFalse(result["items"])


@override_settings(PANDECT_AIRGAP=True)
class PDFComparisonTests(EvidenceViewTestMixin, TestCase):
    def start(self, choices, role="editor"):
        return start_run(
            self.users[role], self.case.pk, "document_comparison", choices
        )[0]

    def test_changed_reordered_unmatched_template_and_gap_against_existing_review(self):
        form = "Use this form for all dock staff reports."
        one = "I saw the ship leave port."
        two = "A red flag was flying."
        first, a = extract(
            self.case,
            "Report X",
            form,
            one,
            two,
            "Bay 4 is shut at 8 am.",
            "Cold.",
            form,
        )
        second, b = extract(
            self.case,
            "Report Y",
            form,
            two,
            one,
            "Bay 4 is shut at 9 am.",
            "Fog.",
            form,
            None,
        )
        run = self.start([a, b])
        # A later extraction must not replace the selected version.
        latest, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": a["id"]}],
        )
        process_run(latest.pk)
        sources = resolve_inputs(run, self.case)
        baseline = copied_text(sources, {})
        self.assertEqual(len(baseline["items"]), 1)
        self.assertEqual(baseline["items"][0]["text"], form.rstrip("."))
        with patch("core.analysis.gateway.GatewayClient.request") as transfer:
            process_run(run.pk)
        transfer.assert_not_called()
        self.assertEqual(process_run(run.pk), "partial")
        result = run.result
        self.assertFalse(run.external_processing)
        self.assertEqual(result.provenance["source_inputs"], run.inputs)
        self.assertEqual(
            Counter(item["label"] for item in result.data["items"]),
            {
                "Possible wording change": 1,
                "Reordered passage": 2,
                "Repeated wording · possible template": 2,
                "Unmatched wording in A": 1,
                "Unmatched wording in B": 1,
                "Page without native text": 1,
            },
        )
        for item in result.data["items"]:
            if item["label"] == "Page without native text":
                (anchor,) = item["anchors"]
                self.assertEqual(anchor["derived_result_id"], b["result_id"])
                (gap,) = anchor["extraction_ranges"]
                self.assertEqual(gap["finding_index"], 6)
                self.assertEqual(gap["original_anchors"][0]["page"], 7)
                continue
            for side, source, anchor in zip(
                "AB", sources, item["anchors"], strict=True
            ):
                self.assertEqual(anchor["derived_result_id"], source.derived_result_id)
                (part,) = anchor["extraction_ranges"]
                self.assertEqual(
                    part["original_anchors"][0]["page"], part["finding_index"] + 1
                )
                if quote := item["values"].get(f"Text in {side}"):
                    self.assertEqual(
                        source.text[anchor["start"] : anchor["end"]], quote
                    )
        self.assertNotEqual(str(latest.result.pk), sources[0].derived_result_id)
        self.assertEqual(sources[0].derived_result_id, a["result_id"])
        with self.assertRaisesMessage(ValidationError, "two different PDFs"):
            self.start([a, a | {"result_id": str(latest.result.pk)}])
        self.assertEqual(DocumentEvidence.objects.count(), 2)
        for record, source in zip((first, second), run.inputs, strict=True):
            record.refresh_from_db()
            self.assertEqual(record.sha256, source["sha256"])
        self.login("viewer")
        url = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        download = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        response = self.client.get(url)
        self.assertContains(response, "<mark>8</mark>")
        self.assertContains(response, "<mark>9</mark>")
        self.assertContains(response, "Nearby match for context only")
        self.assertContains(response, "Page 7")
        self.assertContains(response, "revision order")
        self.assertEqual(
            json.loads(self.client.get(download).content)["result"], result.data
        )
        self.login("outsider")
        for target in (url, download):
            self.assertEqual(self.client.get(target).status_code, 404)
        set_evidence_archive(
            self.users["owner"], self.case.pk, "document", first.pk, archived=True
        )
        self.login("viewer")
        self.assertNotContains(self.client.get(url), form)
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_reject_original_other_formats_mixed_ocr_and_foreign_versions(self):
        _, a = extract(self.case, "Report X", "Opening words.")
        _, b = extract(self.case, "Report Y", "Details.", "Page two.")
        _, text = extract(self.case, "Disguised text", content=b"UTF-8 text")
        _, foreign = extract(self.other_case, "Other report", "Outside case.")
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        with self.assertRaises(PermissionDenied):
            self.start([a, b], "viewer")
        with self.assertRaises(Http404):
            self.start([a, foreign])
        with self.assertRaises(AnalysisError):
            self.start([a, b | {"result_id": foreign["result_id"]}])
        with patch("core.analysis.source_limits.check_material_size") as measure:
            for choices in ([a], [a, b, text]):
                with self.assertRaisesMessage(ValidationError, "two different PDFs"):
                    self.start(choices)
        measure.assert_not_called()
        for choices in ([a, text], [a, b | {"result_id": None}]):
            with self.assertRaises(ValidationError):
                self.start(choices)
        # Legacy native extraction versions may contain OCR on just one page.
        older = AnalysisResult.objects.get(pk=b["result_id"])
        older.data["items"][1]["values"]["Method"] = "Local PDF page OCR"
        AnalysisResult.objects.filter(pk=older.pk).update(data=older.data)
        with self.assertRaisesMessage(ValidationError, "Older results can include OCR"):
            self.start([a, b])
        self.assertFalse(
            AnalysisRun.objects.filter(operation="document_comparison").exists()
        )

    def test_readers_and_download_recheck_the_quoted_page_and_exact_range(self):
        quote = "The west pier was quiet at 8 am."
        _, a = extract(self.case, "First", quote)
        _, b = extract(self.case, "Second", quote.replace("8", "9"))
        run = self.start([a, b])
        process_run(run.pk)
        result = run.result
        self.login("viewer")
        url = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        download = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        browse = reverse("core:analysis:browse", args=[self.case.pk])
        with (
            override_settings(PANDECT_MEDIA_BACKEND="r2"),
            patch("core.analysis.source_resolution.original_exists") as exists,
        ):
            self.assertContains(self.client.get(browse), quote.replace("8", "9"))
        exists.assert_not_called()
        self.assertContains(self.client.get(url), "<mark>8</mark>")
        self.assertEqual(self.client.get(download).status_code, 200)
        finding_target(self.case, result, 0)
        findings = result.findings.annotate(
            raw_item=raw_finding_item(), run_id=F("result__run_id")
        )
        ((finding, _, sources, _),) = resolved_findings(self.case, findings)
        self.assertTrue(
            has_available_citations(
                run.operation, finding.raw_item, {s.id: s for s in sources}
            )
        )
        rows = corpus.rows(self.case, "finding", "", False).filter(pk=finding.pk)
        (locator,) = corpus.discover(
            self.case, False, selected_rows=[("finding", "", rows)]
        )
        self.assertIn(quote, corpus.read_window(self.case, locator)["text"])
        original = AnalysisResult.objects.get(pk=b["result_id"])
        page = original.data["items"][0]
        for change in (
            {"text": quote.replace("8", "7")},
            {"values": page["values"] | {"Page": 2}},
            {"anchors": [{"page": 1, "source_id": a["id"]}]},
        ):
            with self.subTest(change=change):
                AnalysisResult.objects.filter(pk=original.pk).update(
                    data=original.data | {"items": [page | change]}
                )
                response = self.client.get(url)
                self.assertNotContains(response, "The west pier")
                self.assertContains(
                    response,
                    "Source unavailable" if "text" in change else "Result withheld",
                )
                self.assertEqual(self.client.get(download).status_code, 404)
                with self.assertRaises(Http404):
                    finding_target(self.case, result, 0)
                self.assertIsNone(corpus.read_window(self.case, locator))
                self.assertIsNone(corpus.read_saved_window(self.case, locator, 0, 512))
                listing = self.client.get(browse)
                self.assertNotContains(listing, "The west pier")
                self.assertContains(listing, "Finding unavailable")

        AnalysisResult.objects.filter(pk=original.pk).update(data=original.data)
        result.data["items"][0]["anchors"][0]["extraction_ranges"][0]["start"] = 1
        AnalysisResult.objects.filter(pk=result.pk).update(data=result.data)
        self.assertContains(self.client.get(url), "Source unavailable")
        self.assertEqual(self.client.get(download).status_code, 404)
        self.assertIsNone(corpus.read_window(self.case, locator))
        self.assertNotContains(self.client.get(browse), "The west pier")

    def test_revocation_stops_publication_and_retry_keeps_selection(self):
        _, a = extract(self.case, "First", "Reviewed.")
        _, b = extract(self.case, "Second", "Reviewed.")
        run = self.start([a, b])

        def revoke(sources, parameters):
            data = compare(sources, parameters)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return data

        with mock_worker_operation(run, revoke):
            self.assertEqual(process_run(run.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
        retry, created, issue = retry_analysis(
            self.users["owner"], self.case.pk, run.pk
        )
        self.assertTrue(created, issue)
        self.assertEqual(retry.inputs, run.inputs)
        process_run(retry.pk)
        self.assertEqual(retry.result.data["outcome"], "complete")
        url = reverse("core:analysis:detail", args=[self.case.pk, retry.pk])
        self.login("editor")
        self.assertEqual(self.client.get(url).status_code, 404)
        AnalysisResult.objects.filter(pk=a["result_id"]).update(data={})
        self.login("owner")
        self.assertContains(self.client.get(url), "Result withheld")
