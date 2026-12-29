"""Change headings without changing the statement or transaction schema."""

from django.test import SimpleTestCase

from core.analysis.tests.testing import file_source
from document.analysis.deterministic import native_text
from document.analysis.presentation import verify_statement_reviews
from document.tests.test_statement import ROWS, statement_page, statement_pdf


def booked_page(rows=ROWS[:2], amount="Amount (CAD)"):
    labels = {"Posted": "Booked", "Party": "Vendor"}
    return [
        (x, y, labels.get(t, t) if y == 670 else t)
        for x, y, t in statement_page(rows, amount, footnote="* Includes a fee.")
    ]


def net_page():
    return booked_page(
        (
            ROWS[0],
            ROWS[1],
            ("3", "2026-09-03", "", "S-11", "River Lane", "Partial refund", "+2.00"),
            ("4", "", "", "", "", "Total", "-25.30"),
            ("5", "", "", "", "", "Balance carried forward", "47.00"),
        ),
        "Net (CAD)",
    )


def reordered_page():
    # Vendor now follows Kind and amounts start well inside their column.
    return [
        ({305: 430, 430: 305}.get(x, x) + (30 if x == 575 and y < 670 else 0), y, t)
        for x, y, t in booked_page()
    ]


def overlap_page():
    return booked_page() + [(575, 650, "+9.99")]


def extract(cells):
    return native_text([file_source(statement_pdf(cells))], {})["items"][0]


class BookedTests(SimpleTestCase):
    def test_aliases_retain_literal_cells_dates_units_and_reviews(self):
        standard = extract(statement_page(ROWS[:2], footnote="* Includes a fee."))
        renamed = extract(booked_page())
        self.assertEqual(renamed["transactions"], standard["transactions"])
        self.assertEqual(renamed["statement"]["rows"], standard["statement"]["rows"])
        net = extract(net_page())
        self.assertEqual(
            [c["text"] for c in net["statement"]["columns"]],
            [
                "Line",
                "Booked",
                "Authorized",
                "Reference",
                "Vendor",
                "Kind",
                "Net (CAD)",
            ],
        )
        first, second, refund, total, carry = net["transactions"]["entries"]
        self.assertEqual(
            (first["authorized"], first["posted"]), ("2026-08-29", "2026-09-01")
        )
        self.assertIsNone(second["authorized"])
        self.assertEqual((refund["amount"], refund["currency"]), ("+2.00", "CAD"))
        self.assertEqual(
            refund["comparisons"]["Reconcile shared reference"]["line"], "2"
        )
        self.assertEqual(total["context"], "Total only")
        self.assertEqual(carry["context"], "Balance only")
        displayed = [dict(net, index=0)]
        verify_statement_reviews(displayed, [net])
        self.assertIn("transactions", displayed[0])
        net["statement"]["columns"][-1]["text"] = "Net (USD)"
        verify_statement_reviews(displayed, [net])
        self.assertNotIn("transactions", displayed[0])

    def test_unknown_unit_and_wrong_sign_stay_visible(self):
        rows = [(*ROWS[0][:-1], "+12.30")]
        for unit in ("Net", "Net ($)", "Net (USD)"):
            page = extract(booked_page(rows, unit))
            self.assertIsNone(page["statement"]["unit"])
            self.assertEqual(
                page["transactions"]["entries"][0]["issues"],
                ["Check amount sign", "Unknown currency"],
            )

    def test_overlapping_amount_and_reordered_or_mixed_columns_keep_only_text(self):
        cells = booked_page()
        for page in (
            overlap_page(),
            reordered_page(),
            [(x, y, "Party" if t == "Vendor" else t) for x, y, t in cells],
            [(x + 8 if y == 650 and x == 575 else x, y, t) for x, y, t in cells],
        ):
            item = extract(page)
            self.assertIn("Booked", item["text"])
            self.assertIn("-12.30", item["text"])
            self.assertIn("reading order", item["values"]["Coverage"])
            self.assertNotIn("statement", item)
            self.assertNotIn("transactions", item)
