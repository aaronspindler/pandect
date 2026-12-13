"""Only synthetic, manually labelled statement rows enter these checks."""

from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.retries import retry_analysis
from core.analysis.services import start_run
from core.analysis.tests.testing import file_source, retry_token
from core.analysis.worker import process_run
from core.models import AnalysisResult, ImportantItem
from core.tests.testing import EvidenceViewTestMixin
from document.analysis.deterministic import native_text
from document.models import DocumentEvidence
from document.tests.test_statement import ROWS, statement_page, statement_pdf

PURCHASE = ("1", "2026-09-02", "2026-09-01", "S-10", "Market", "Purchase", "-12.30")


def reviewed_statement():
    first = [
        PURCHASE,
        ("2", "2026-09-03", "", "S-11", "Shop", "Recurring charge", "-5.30"),
        ("3", "2026-09-03", "", "S-12", "Account", "Subtotal", "-17.60"),
        ("4", "2026-09-03", "", "S-13", "Account", "Balance carried forward", "82.40"),
    ]
    later = [
        ("5", "2026-09-04", "", "S-10", "Market", "Posted replacement", "-13.30"),
        ("6", "2026-09-05", "", "S-10", "Market", "Partial refund", "+2.00"),
        ("7", *PURCHASE[1:]),
        ("8", "2026-09-06", "", "S-14", "Savings", "Transfer", "-10.00"),
        ("9", "2026-09-07", "", "S-15", "Store", "Invoice", "9.90"),
        ("10", "09/08/26", "", "S-16", "Unknown", "Purchase", "-3.10"),
        ("11", *PURCHASE[1:-1], "-19.30"),
    ]
    return statement_pdf(statement_page(first), statement_page(later))


class TransactionTests(SimpleTestCase):
    def test_reviewed_links_and_exclusions_against_manual_row_matching(self):
        source = file_source(reviewed_statement())
        result = native_text([source], {})
        first, second = result["items"]
        purchase, recurring, subtotal, balance = first["transactions"]["entries"]
        self.assertEqual(first["transactions"]["version"], "1")
        self.assertEqual(
            purchase["line_object"], first["statement"]["rows"][0][0]["object"]
        )
        self.assertEqual(purchase["amount"], "-12.30")
        self.assertEqual(purchase["currency"], "CAD")
        self.assertEqual(purchase["reference"], "S-10")
        self.assertEqual(purchase["party"], "Market")
        self.assertEqual(purchase["authorized"], "2026-09-01")
        self.assertEqual(purchase["posted"], "2026-09-02")
        self.assertEqual(recurring["kind"], "Recurring charge")
        self.assertFalse(recurring["issues"])
        self.assertEqual(subtotal["context"], "Subtotal only")
        self.assertEqual(balance["context"], "Balance only")
        entries = second["transactions"]["entries"]
        self.assertEqual(entries[0]["amount"], "-13.30")
        self.assertEqual(entries[1]["amount"], "+2.00")
        self.assertEqual(entries[3]["context"], "Check both sides of the transfer")
        self.assertEqual(entries[4]["context"], "Payment unconfirmed")
        self.assertIsNone(entries[5]["party"])
        self.assertIsNone(entries[5]["posted"])
        self.assertEqual(
            entries[5]["issues"], ["Unclear posting date", "Unknown party"]
        )
        # The raw page has cell links but no cross-page comparisons. A reviewer
        # must find the purchase manually for these four pre-labelled lines.
        target = {"item": 1, "line": "1", "object": purchase["line_object"]}
        self.assertEqual(
            {e["line"]: e["comparisons"] for e in entries if "comparisons" in e},
            {
                "5": {"Reconcile shared reference": target},
                "6": {"Reconcile shared reference": target},
                "7": {"Possible duplicate": target},
                "11": {"Conflicting reference": target},
            },
        )
        for page in result["items"]:
            self.assertNotIn("total", page["transactions"])
            for entry, row in zip(
                page["transactions"]["entries"], page["statement"]["rows"], strict=True
            ):
                self.assertEqual(entry["line_object"], row[0]["object"])
                self.assertEqual(entry["amount"], row[-1]["text"])

    def test_unclear_units_dates_precision_and_multiple_amounts_never_guessed(self):
        rows = [
            ("1", "2026-02-30", "2026-09-01", "?", "?", "Purchase", "-3.100"),
            ("2", "2026-09-02", "2026-09-03", "R", "A", "Refund", "-2.00"),
            ("3", "2026-09-03", "03/04/26", "X", "B", "Split", "+3.40 -2.00"),
        ]
        pdf = statement_pdf(
            statement_page(rows, "Amount ($)"),
            statement_page([("4", *ROWS[1][1:])], "Amount (USD)"),
        )
        first, second = native_text([file_source(pdf)], {})["items"]
        unknown, refund, split = first["transactions"]["entries"]
        self.assertIsNone(unknown["currency"])
        self.assertIsNone(unknown["amount"])
        self.assertIsNone(unknown["reference"])
        self.assertIsNone(unknown["posted"])
        self.assertIn("Unknown currency", unknown["issues"])
        self.assertIn("Check amount sign", refund["issues"])
        self.assertIn("Authorization after posting", refund["issues"])
        self.assertIsNone(split["kind"])
        self.assertIsNone(split["amount"])
        self.assertIsNone(split["authorized"])
        self.assertEqual(first["statement"]["rows"][2][-1]["text"], "+3.40 -2.00")
        self.assertEqual(second["transactions"]["entries"][0]["currency"], "USD")

    def test_distinct_accounts_stay_separate(self):
        other = statement_page([PURCHASE])
        other[1] = (148, 750, "AC-222")
        sources = [
            file_source(statement_pdf(page))
            for page in (statement_page([PURCHASE]), other)
        ]
        for item in native_text(sources, {})["items"]:
            self.assertFalse(item["transactions"]["duplicate_document"])
            self.assertNotIn("comparisons", item["transactions"]["entries"][0])

    def test_sparse_rows_do_not_match_and_overflow_retains_pages(self):
        def sparse_page(start, count):
            return statement_page(
                [(str(n), "", "", "", "", "", "") for n in range(start, start + count)]
            )

        pages = [sparse_page(start, 25) for start in range(1, 1001, 25)]
        result = native_text([file_source(statement_pdf(*pages))], {})
        entries = [
            e for item in result["items"] for e in item["transactions"]["entries"]
        ]
        self.assertEqual(len(entries), 1000)
        self.assertFalse(any("comparisons" in entry for entry in entries))
        pages.append(sparse_page(1001, 1))
        partial = native_text([file_source(statement_pdf(*pages))], {})
        self.assertEqual(partial["outcome"], "partial")
        self.assertIn("Transaction checks skipped", " ".join(partial["warnings"]))
        for item in partial["items"]:
            self.assertIn("statement", item)
            self.assertNotIn("transactions", item)


class TransactionReaderTests(EvidenceViewTestMixin, TestCase):
    def start(self, copies=1):
        originals = [
            DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["editor"],
                title=f"Statement {number}",
                file=ContentFile(reviewed_statement(), name="statement.pdf"),
            )
            for number in range(copies)
        ]
        run, _ = start_run(
            self.users["editor"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(doc.pk)} for doc in originals],
        )
        process_run(run.pk)
        run.refresh_from_db()
        return run

    def test_copy_warning_and_retained_page_decisions_are_case_scoped(self):
        run = self.start(copies=2)
        saved = run.result.data
        self.assertTrue(
            all(item["transactions"]["duplicate_document"] for item in saved["items"])
        )
        args = [self.case.pk, run.pk]
        detail = reverse("core:analysis:detail", args=args, query={"finding": 2})
        self.login("editor")
        page = self.client.get(detail)
        self.assertContains(page, "same checksum")
        self.assertContains(page, "Totals withheld")
        self.assertContains(page, "Compare item 1, line 1")
        self.assertEqual(
            self.client.post(
                page.context["important_action_url"], {"action": "mark"}
            ).status_code,
            302,
        )
        item = ImportantItem.objects.get(finding_result=run.result, item_index=1)
        notes = self.client.get(detail).context["important_notes_url"]
        for role, note in (
            ("editor", "S-10 line 7 repeats line 1."),
            ("owner", "Correction on S-10 line 5 remains disputed."),
        ):
            self.login(role)
            self.assertEqual(self.client.post(notes, {"body": note}).status_code, 302)
        self.assertEqual(
            list(item.notes.values_list("author__username", flat=True)),
            ["owner", "editor"],
        )
        self.login("viewer")
        self.assertContains(self.client.get(notes), "remains disputed")
        self.assertNotContains(self.client.get(detail), "Add note")
        self.assertEqual(
            self.client.post(notes, {"body": "overwrite"}).status_code, 403
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for url in (detail, notes, reverse("core:analysis:download", args=args)):
            self.assertEqual(self.client.get(url).status_code, 404)
        run.result.refresh_from_db()
        self.assertEqual(run.result.data, saved)

    def test_run_again_preserves_legacy_layout(self):
        with patch(
            "document.analysis.deterministic.add_transactions", return_value=None
        ):
            old = self.start()
        old_data = old.result.data
        self.login("editor")
        args = [self.case.pk, old.pk]
        prior = self.client.get(
            reverse("core:analysis:detail", args=args), {"finding": 2}
        )
        self.assertContains(prior, "Partial refund")
        self.assertNotContains(prior, "Compare item")
        editor = self.users["editor"]
        run, created, error = retry_analysis(
            editor,
            *args,
            route_token=retry_token(self.case, editor, old),
        )
        self.assertTrue(created, error)
        process_run(run.pk)
        old.result.refresh_from_db()
        self.assertEqual(old.result.data, old_data)
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        page = self.client.get(detail, {"finding": 2})
        self.assertContains(page, "Compare item 1, line 1", count=4)

    def test_changed_rows_and_stale_comparisons_withhold_only_review(self):
        run = self.start()
        detail = reverse(
            "core:analysis:detail", args=[self.case.pk, run.pk], query={"finding": 2}
        )
        self.login("editor")
        page = self.client.get(detail)
        self.client.post(page.context["important_action_url"], {"action": "mark"})
        notes = self.client.get(detail).context["important_notes_url"]
        self.client.post(notes, {"body": "Keep the dated review."})
        first, second = run.result.data["items"]
        entry = second["transactions"]["entries"][0]
        match = entry["comparisons"]["Reconcile shared reference"]
        row = second["statement"]["rows"][0]
        for obj, field, changed in (
            (entry, "line_object", -1),
            (row[-1], "text", "-20.00"),
            (row[5], "text", "Invoice"),
            (row[3], "text", "Other"),
            (first["statement"]["rows"][0][-1], "text", "-99.00"),
            (match, "item", 2),
            (match, "line", "2"),
            (match, "object", first["statement"]["rows"][1][0]["object"]),
        ):
            with self.subTest(field=field, changed=changed):
                original = obj[field]
                obj[field] = changed
                AnalysisResult.objects.filter(pk=run.result.pk).update(
                    data=run.result.data
                )
                obj[field] = original
                page = self.client.get(detail)
                self.assertContains(page, "saved transaction review is unavailable")
                self.assertNotContains(page, "Compare item")
                self.assertContains(page, "Partial refund")
                self.assertContains(page, "statement_cell=")
                self.assertContains(page, "Notes · 1")
        self.assertContains(self.client.get(notes), "Keep the dated review.")
