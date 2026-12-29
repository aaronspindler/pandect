"""A single, generated Canadian export. All timestamps and identifiers are fictional."""

import csv
import hashlib
import io
import re
from contextlib import contextmanager
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase

from cases.models import CaseMembership
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence

HEADER = "Account,Authorized,Posted,Reference,Description,Kind,Amount,Currency"
ACCOUNT = "000000012345"
AUTHORIZED = "2026-09-01T19:30-04:00"
BOOKED = "2026-09-02T00:31:15Z"
PENDING = (ACCOUNT, AUTHORIZED, "", "C-1", "Market, East", "Pending", "-12.30", "CAD")
POSTED = (
    ACCOUNT,
    AUTHORIZED,
    BOOKED,
    "C-1",
    "Market, East",
    "Posted replacement",
    "-12.30",
    "CAD",
)
PURCHASE = (ACCOUNT, "", "2026-09-02", "C-2", "Tickets", "Purchase", "-5.00", "CAD")
REFUND = (
    ACCOUNT,
    "",
    "2026-09-03",
    "C-1",
    "Market, East",
    "Partial refund",
    "+2.00",
    "CAD",
)
REVERSAL = (ACCOUNT, "", "2026-09-04", "C-2", "Tickets", "Reversal", "+5.00", "CAD")


def change(row, **values):
    return tuple(
        values.get(name, value)
        for name, value in zip(HEADER.split(","), row, strict=True)
    )


def export(*rows):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(HEADER.split(","))
    writer.writerows(rows)
    return output.getvalue().encode("utf-8-sig")


def sample():
    return export(
        PENDING,
        POSTED,
        REFUND,
        PURCHASE,
        REVERSAL,
        change(PURCHASE, Reference="C-3"),
        change(PURCHASE, Reference="C-4"),
        POSTED,
        change(PURCHASE, Reference="C-5", Amount="5.00"),
    )


def preview(content):
    return run_parser("document_preview", content, options={"bank_csv": True})


class BankPreviewTests(SimpleTestCase):
    def test_one_line_per_record_distinct_clocks_and_reversible_links(self):
        parsed = preview(sample())
        bank = parsed["bank"]
        self.assertNotIn(ACCOUNT, str(bank))
        rows = bank["rows"]
        self.assertEqual([r["number"] for r in rows], list(range(2, 11)))
        self.assertEqual(
            [r["links"] for r in rows],
            [
                [["Possible replacement", 3]],
                [["Pending", 2], ["Partial refund", 4], ["Possible repeat", 9]],
                [["Posted replacement", 3]],
                [["Reversal", 6]],
                [["Purchase", 5]],
                [],
                [],
                [["Possible repeat", 3]],
                [],
            ],
        )
        self.assertEqual(
            [r["issues"] for r in rows], [[]] * 8 + [["Check amount sign"]]
        )
        self.assertEqual(
            [c["value"] for c in rows[1]["cells"]], ["••••2345", *POSTED[1:]]
        )
        self.assertEqual(rows[1]["cells"][4]["source"], '"Market, East"')
        self.assertEqual(
            [
                r["cells"][i]["precision"]
                for r, i in ((rows[0], 1), (rows[0], 2), (rows[1], 2), (rows[2], 2))
            ],
            ["Minute", "", "Second", "Day"],
        )
        self.assertNotIn("bank", run_parser("document", sample()))
        self.assertNotIn("bank", preview(b"Date,Name\n2026-09-02,Other"))
        self.assertEqual(preview(export())["bank"]["rows"], [])

    def test_invalid_rows_and_incompatible_groups_never_supply_replacements(self):
        for row, reason in (
            (change(POSTED, Amount="-0.00"), "amount"),
            (change(POSTED, Amount="+12.30"), "sign"),
            (change(POSTED, Authorized="2026-09-01T19:30"), "authorization"),
            (change(POSTED, Posted="09/01/26"), "posting"),
            (change(POSTED, Posted="2026-09-02T00:30+00:99"), "posting"),
            (change(POSTED, Posted="2026-09-01T23:29Z"), "after posting"),
            (change(POSTED, Posted="2026-02-29"), "posting"),
            (change(POSTED, Currency="$"), "currency"),
            (change(POSTED, Currency="USD"), "currency"),
            (change(POSTED, Account="****2345"), "account"),
            (change(POSTED, Account="111111112345"), "account"),
            (change(POSTED, Description="Other"), "reference"),
            (change(POSTED, Amount="-11.00"), "reference"),
            (change(POSTED, Kind="Balance"), "kind"),
            (change(PENDING, Posted=BOOKED), "posting"),
            (change(REFUND, Amount="+24.60"), "reference"),
            (change(REVERSAL, Reference="C-1"), "reference"),
        ):
            with self.subTest(reason=reason, row=row):
                rows = preview(export(PENDING, row))["bank"]["rows"]
                self.assertFalse(any(r["links"] for r in rows))
                self.assertIn(reason, " ".join(rows[1]["issues"]).lower())

    def test_check_order_only_at_shared_precision_and_ignore_placeholder_ids(self):
        unknown = export(
            change(PURCHASE, Reference="Unknown"), change(REVERSAL, Reference="Unknown")
        )
        for entry in preview(unknown)["bank"]["rows"]:
            self.assertIn("Check reference", entry["issues"])
            self.assertFalse(entry["links"])
        row = change(
            PURCHASE, Authorized="2026-09-02T10:00:45-04:00", Posted="2026-09-02T14:00Z"
        )
        self.assertEqual(preview(export(row))["bank"]["rows"][0]["issues"], [])
        for posted in ("2026-09-02T13:59Z", "2026-09-02T14:00:44Z"):
            early = export(change(row, Posted=posted))
            self.assertIn(
                "Authorization after posting",
                preview(early)["bank"]["rows"][0]["issues"],
            )

    def test_day_only_posting_cannot_hide_a_credit_before_authorization(self):
        stamp = "2026-09-02T10:00-04:00"
        for debit, credit in (
            (PURCHASE, REVERSAL),
            (PURCHASE, change(REVERSAL, Kind="Refund")),
            (POSTED, REFUND),
        ):
            charge = change(debit, Authorized=stamp, Posted="2026-09-02")
            records = (
                [charge]
                if debit == PURCHASE
                else [change(PENDING, Authorized=stamp), charge]
            )
            for early in (
                change(credit, Posted="2026-09-02T13:59Z"),
                change(credit, Authorized="2026-09-02T13:59Z"),
            ):
                with self.subTest(kind=credit[5], early=early):
                    rows = preview(export(*records, early))["bank"]["rows"]
                    self.assertTrue(
                        all(row["issues"] and not row["links"] for row in rows)
                    )
            valid = change(credit, Posted="2026-09-02T14:01Z")
            rows = preview(export(*records, valid))["bank"]["rows"]
            self.assertTrue(all(row["links"] and not row["issues"] for row in rows))

    def test_order_independence_ambiguous_sequences_and_masked_literals(self):
        reverse = preview(export(REFUND, POSTED, PENDING))["bank"]["rows"]
        self.assertEqual(reverse[1]["links"], [["Pending", 4], ["Partial refund", 2]])
        for records in (
            (PENDING, POSTED, change(POSTED, Posted="2026-09-03")),
            (PENDING, POSTED, change(REFUND, Amount="+12.30")),
            (PENDING, POSTED, change(REFUND, Posted="2026-08-30")),
            (PURCHASE, change(REVERSAL, Amount="+4.99")),
            (PENDING, change(POSTED, Authorized="2026-08-31")),
            (PENDING, POSTED, REFUND, change(REFUND, Amount="+1.00")),
        ):
            rows = preview(export(*records))["bank"]["rows"]
            self.assertTrue(all(r["issues"] and not r["links"] for r in rows))
        data = export(
            change(PURCHASE, Description="Card 1234 5678 9012"),
            change(REVERSAL, Description="Card 1234 5678 9012", Kind="Refund"),
        )
        parsed = preview(data)
        self.assertNotIn(ACCOUNT, str(parsed))
        self.assertNotIn("1234 5678 9012", str(parsed))
        self.assertEqual(parsed["bank"]["rows"][0]["links"], [["Refund", 3]])
        self.assertEqual(len(preview(export(*([PENDING] * 100)))["bank"]["rows"]), 100)

    def test_all_or_nothing_structure_and_limits(self):
        for content in (
            export(PENDING[:-1]),
            export(PENDING, change(PURCHASE, Description="break\u2028here")),
            export(PENDING).replace(b'"Market, East"', b'Mar"ket'),
            export((*POSTED, "extra")),
            export(PENDING, change(PURCHASE, Description="line\nbreak")),
            export(PURCHASE) + b'"unclosed',
            export(PURCHASE) + b"\n",
            export(*([PENDING] * 101)),
            export(change(PENDING, Description="x" * 161)),
            export() + b"x" * (64 * 1024),
        ):
            bank = preview(content)["bank"]
            self.assertTrue(bank["gap"])
            self.assertFalse(bank.get("rows"))
            self.assertNotIn(ACCOUNT, str(bank))


class BankReaderTests(EvidenceViewTestMixin, TestCase):
    def document(self, case, data):
        return DocumentEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title="Card activity",
            file=ContentFile(data, name="activity.csv"),
        )

    def test_masked_literal_anchors_repeat_and_unchanged_original(self):
        data = export(
            PURCHASE,
            change(
                PURCHASE,
                Reference="C-3",
                Description='=HYPERLINK("https://example.test/","<script>")',
            ),
        )
        digest = hashlib.sha256(data).hexdigest()
        item = self.document(self.case, data)
        self.document(self.other_case, data)
        url = self.url("detail", item, kind="document")
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            response = self.client.get(url)
            self.assertContains(response, "Bank activity")
            self.assertNotContains(response, ACCOUNT)
            self.assertContains(response, "••••2345")
            self.assertContains(response, "=HYPERLINK")
            self.assertContains(response, "&lt;script&gt;")
            self.assertNotContains(response, '<a href="https://example.test/')
            self.assertNotContains(response, "Matching exports")
            self.assertIn("no-store", response["Cache-Control"])
            anchors = re.findall(r'href="#(bank-[0-9a-f]{64}-\d+-\d+)"', response.text)
            self.assertEqual(
                anchors, [f"bank-{digest}-{r}-{c}" for r in (2, 3) for c in range(1, 9)]
            )
            for anchor in anchors:
                self.assertContains(response, f'id="{anchor}"', count=1)
        self.document(self.case, data)
        self.assertContains(self.client.get(url), "Matching exports")
        self.assertContains(self.client.get(url, {"bank_text": "1"}), ACCOUNT)
        original = self.client.get(self.url("download", item, kind="document"))
        self.assertEqual(b"".join(original.streaming_content), data)
        DocumentEvidence.objects.filter(pk=item.pk).update(sha256="0" * 64)
        self.assertNotContains(self.client.get(url), "Bank activity")
        self.login("outsider")
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_recheck_after_queue_and_on_failed_parse(self):
        item = self.document(self.case, sample())
        url = self.url("detail", item, kind="document")
        self.login("viewer")

        @contextmanager
        def revoke(*args):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            yield

        with (
            patch("document.previews.preview_slot", revoke),
            patch("document.previews.read_source") as read,
        ):
            self.assertEqual(self.client.get(url).status_code, 404)
        read.assert_not_called()

        self.login("editor")

        def fail(*args, **kwargs):
            from core.analysis.errors import AnalysisError

            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            raise AnalysisError("malformed_input")

        with patch("document.previews.run_parser", side_effect=fail):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_empty_unavailable_archived_and_cross_case(self):
        self.login("viewer")
        item = self.document(self.case, export())
        self.assertContains(
            self.client.get(self.url("detail", item, kind="document")),
            "No activity rows",
        )
        bad = self.document(self.case, export(PENDING[:-1]))
        response = self.client.get(self.url("detail", bad, kind="document"))
        self.assertContains(response, "Bank rows withheld")
        self.assertNotContains(response, ACCOUNT)
        foreign = self.document(self.other_case, sample())
        self.assertEqual(
            self.client.get(self.url("detail", foreign, kind="document")).status_code,
            404,
        )
        self.login("editor")
        self.client.post(self.url("archive", item, kind="document"))
        item.refresh_from_db()
        self.assertTrue(item.is_archived)
        self.login("viewer")
        self.assertContains(
            self.client.get(self.url("detail", item, kind="document")),
            "No activity rows",
        )

    def test_revocation_during_parse_denies_inspection(self):
        item = self.document(self.case, sample())
        url = self.url("detail", item, kind="document")
        self.login("viewer")

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            return run_parser(*args, **kwargs)

        with patch("document.previews.run_parser", side_effect=revoke):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(url, {"bank_text": "1"}).status_code, 404)
