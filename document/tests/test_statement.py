"""Generated, column-first PDF text streams with known visual rows."""

import io
import json
import re
from html import unescape
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject

from cases.models import CaseMembership
from core.analysis.services import start_run
from core.analysis.tests.testing import file_source
from core.analysis.worker import process_run
from core.models import AnalysisResult
from core.parser_contract import valid_region
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from document.analysis.deterministic import native_text
from document.models import DocumentEvidence
from document.tests.test_analysis import pdf_bytes

PAGE_WIDTH = 680
X = (25, 68, 148, 228, 305, 430, 575)
ROWS = (
    ("1", "2026-09-01", "2026-08-29", "S-10", "Market House*", "Purchase", "-12.30"),
    ("2", "2026-09-02", "", "S-11", "River Lane", "Purchase", "-15.00"),
    ("4", "2026-09-03", "", "S-12", "Account", "Balance carried forward", "47.00"),
    ("5", "2026-09-04", "", "S-13", "River Lane", "Partial refund", "+2.00"),
)


def statement_page(
    rows, amount="Amount (CAD)", *, footnote=None, period="September 2026"
):
    headers = ("Line", "Posted", "Authorized", "Reference", "Party", "Kind", amount)
    cells = [
        (25, 750, "Account:"),
        (148, 750, "AC-012"),
        (25, 730, "Period:"),
        (148, 730, period),
        (290, 700, "Statement activity"),
    ]
    for i, row in enumerate((headers, *rows)):
        cells.extend(
            (x, 670 - i * 20, text) for x, text in zip(X, row, strict=True) if text
        )
    if footnote:
        cells.append((25, 40, footnote))
    return cells


def statement_pdf(*pages):
    writer = PdfWriter(clone_from=io.BytesIO(pdf_bytes(*[""] * len(pages))))
    for page, cells in zip(writer.pages, pages, strict=True):
        page.mediabox.upper_right = (PAGE_WIDTH, 792)
        stream = DecodedStreamObject()
        # Deliberately paint whole columns first, starting with the rightmost.
        stream.set_data(
            b"\n".join(
                f"BT /F1 10 Tf {x} {y} Td ({text}) Tj ET".encode("ascii")
                for x, y, text in sorted(cells, reverse=True)
            )
        )
        page.replace_contents(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def two_page_statement():
    return statement_pdf(
        statement_page(ROWS[:2], "Amount", footnote="* Includes a fee."),
        statement_page(ROWS[2:]),
    )


class StatementTests(SimpleTestCase):
    def test_visual_rows_over_plain_text_and_page_local_headings(self):
        original = two_page_statement()
        source = file_source(original)
        result = native_text([source], {})
        self.assertEqual(result["outcome"], "partial")
        pages = result["items"]
        # Baseline: count exact visual rows represented by a native text line.
        native_lines = {
            " ".join(line.split())
            for page in pages
            for line in page["text"].splitlines()
        }
        self.assertFalse(
            any(" ".join(filter(None, row)) in native_lines for row in ROWS)
        )
        visual_rows = []
        for number, page in enumerate(pages, start=1):
            self.assertEqual(page["anchors"], [source.anchor(page=number)])
            layout = page["statement"]
            self.assertEqual(layout["fields"][0]["value"]["text"], "AC-012")
            self.assertEqual(layout["heading"]["text"], "Statement activity")
            self.assertEqual(layout["columns"][4]["text"], "Party")
            self.assertTrue(valid_region(layout["columns"][4]["region"]))
            for i, row in enumerate(layout["rows"], start=1):
                visual_rows.append(tuple(c["text"] if c else "" for c in row))
                for x, cell in zip(X, row, strict=True):
                    if cell:
                        self.assertTrue(valid_region(cell["region"]))
                        left, top, _, bottom = cell["region"]
                        self.assertAlmostEqual(PAGE_WIDTH * left, x, delta=3)
                        self.assertLess(792 * top, 122 + 20 * i)
                        self.assertAlmostEqual(792 * bottom, 122 + 20 * i, delta=3)
        self.assertEqual(tuple(visual_rows), ROWS)
        first, second = (page["statement"] for page in pages)
        self.assertIsNone(first["unit"])
        self.assertIn("Currency unclear", first["issues"][0])
        self.assertEqual(first["footnote"]["text"], "* Includes a fee.")
        self.assertEqual(second["unit"], "CAD")
        self.assertEqual(second["issues"], ["Expected line 3 but found line 4."])
        self.assertIsNone(second["footnote"])
        self.assertEqual(source.item.file.storage.content, original)

    def test_unverified_order_or_budget_withholds_layout_but_keeps_text(self):
        cells = statement_page(ROWS[:2])
        spill = statement_page([("1", "W" * 10, "", "R1", "A", "B", "+15.50")])
        for page, budget, message in (
            (cells + [(575, 650, "999.99")], 10000, "reading order"),
            (cells + [(545, 610, "999.99")], 10000, "reading order"),
            (spill, 10000, "reading order"),
            (cells, 100, "limit"),
        ):
            with self.subTest(message=message):
                result = run_parser(
                    "document", statement_pdf(page), options={"layout_budget": budget}
                )["pages"][0]
                self.assertNotIn("statement", result)
                self.assertIn(message, result["layout_gap"])
                self.assertIn("September 2026", result["text"])

    def test_ambiguous_fields_unit_and_missing_footnote_stay_unresolved(self):
        cells = statement_page(ROWS[:1], "Amount ($)")
        cells.append((300, 750, "AC-999"))
        result = native_text([file_source(statement_pdf(cells))], {})
        self.assertEqual(result["outcome"], "partial")
        layout = result["items"][0]["statement"]
        self.assertIsNone(layout["fields"][0]["value"])
        self.assertIsNone(layout["unit"])
        self.assertEqual(len(layout["issues"]), 3)
        self.assertIn("footnote", layout["issues"][-1])

    def test_complete_layout_and_missing_continuation_header(self):
        page = statement_page(ROWS[:2], "Amount (USD)", footnote="* Includes a fee.")
        result = native_text([file_source(statement_pdf(page))], {})
        self.assertEqual(result["outcome"], "complete")
        self.assertEqual(result["items"][0]["statement"]["unit"], "USD")
        continuation = [(x, 700, t) for x, t in zip(X, ROWS[2], strict=True) if t]
        mixed = native_text([file_source(statement_pdf(page, continuation, []))], {})
        self.assertEqual(mixed["outcome"], "partial")
        self.assertNotIn("statement", mixed["items"][1])
        self.assertIn("headings", mixed["items"][1]["values"]["Coverage"])
        self.assertNotIn("statement", mixed["items"][2])
        self.assertIn("No native text", mixed["items"][2]["values"]["Coverage"])


class StatementReaderTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Synthetic September statement",
            file=ContentFile(two_page_statement(), name="statement.pdf"),
        )
        self.selections = [{"kind": "document", "id": str(self.document.pk)}]

    def start(self, previous=None):
        run, _ = start_run(
            self.users["editor"],
            self.case.pk,
            "native_text",
            self.selections,
            previous_run=previous,
        )
        return run

    def test_versioned_rows_and_links_recheck_page_file_and_access(self):
        run = self.start()
        with patch("core.analysis.gateway.GatewayClient.request") as gateway:
            process_run(run.pk)
        gateway.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "partial", run.error_code)
        self.assertEqual(run.result.provenance["method_version"], "6")
        self.assertEqual(run.result.passages.count(), 2)
        rerun = self.start(run)
        process_run(rerun.pk)
        self.assertNotEqual(run.result.pk, rerun.result.pk)
        self.assertEqual(
            run.result.data["items"][1]["statement"],
            rerun.result.data["items"][1]["statement"],
        )
        self.login("viewer")
        args = [self.case.pk, run.pk]
        detail = reverse("core:analysis:detail", args=args)
        download = reverse("core:analysis:download", args=args)
        data = json.loads(self.client.get(download).content)
        self.assertEqual(data["result"]["items"], run.result.data["items"])
        self.assertContains(self.client.get(detail), "Currency unclear")
        page = self.client.get(detail, {"finding": 2})
        self.assertContains(page, "Balance carried forward")
        link = unescape(
            re.search(r'href="([^"]*statement_cell=[^"]+)">\+2.00</a>', page.text)[1]
        )
        original = self.client.get(link)
        self.assertContains(original, "Back to statement")
        self.assertContains(original, "Marked on page 2")
        self.assertContains(original, "marked-image-preview")
        wrong_page = self.client.get(link.replace("document_page=2", "document_page=1"))
        self.assertNotContains(wrong_page, "marked-image-preview")
        self.assertContains(wrong_page, "reference could not be verified")
        self.login("outsider")
        for url in (detail, download, link):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.login("viewer")
        DocumentEvidence.objects.filter(pk=self.document.pk).update(sha256="a" * 64)
        self.assertNotContains(self.client.get(link), "marked-image-preview")
        self.assertNotContains(self.client.get(detail), "Currency unclear")
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_reference_checks_original_page_source_and_unpadded_bounds(self):
        run = self.start()
        process_run(run.pk)
        self.login("viewer")
        result = run.result
        entry = result.data["items"][1]
        amount = entry["statement"]["rows"][1][-1]
        address = f"{result.pk}.1.{amount['object']}"
        url = self.url("detail", self.document, kind="document")

        def unmarked(page):
            response = self.client.get(
                url, {"document_page": page, "statement_cell": address}
            )
            self.assertContains(response, "reference could not be verified")
            self.assertNotContains(response, "marked-image-preview")

        passage = result.passages.filter(item_index=1)
        passage.update(anchors=[entry["anchors"][0] | {"page": 1}])
        unmarked(1)
        passage.update(anchors=entry["anchors"])
        for target, key, bad in (
            (entry, "source_ids", ["other"]),
            (entry["anchors"][0], "source_id", "other"),
            (entry["values"], "Input SHA-256", "a" * 64),
            (entry["values"], "Page", 1),
            (entry["values"], "Method", "Local PDF page OCR"),
            (amount, "region", [-0.01, 0, 0.5, 1]),
            (amount, "region", [0, 0, 0, 1]),
            (amount, "region", [0, 0, 1]),
            (entry["statement"]["heading"], "object", amount["object"]),
            (entry["statement"], "heading", None),
            (entry["statement"], "fields", ["invalid"]),
            (entry["statement"], "rows", [[None]]),
            (entry, "statement", {"fields": []}),
        ):
            with self.subTest(key=key, bad=bad):
                original = target[key]
                target[key] = bad
                AnalysisResult.objects.filter(pk=result.pk).update(data=result.data)
                target[key] = original
                unmarked(2)
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        fallback = self.client.get(detail, {"finding": 2})
        self.assertContains(fallback, "The saved statement layout is unavailable.")
        self.assertContains(fallback, "Balance carried forward")
        self.assertNotContains(fallback, "statement_cell=")

    def test_revocation_during_extraction_stops_publication(self):
        run = self.start()

        def revoke(*args, **kwargs):
            parsed = run_parser(*args, **kwargs)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return parsed

        with patch("document.analysis.deterministic.run_parser", side_effect=revoke):
            self.assertEqual(process_run(run.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
