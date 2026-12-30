"""Synthetic order history alongside an independently retained bank statement."""

import json
import re
from datetime import timedelta
from html import unescape
from io import BytesIO
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from cases.transfer_archive import TransferError
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError, graph_file_id
from cases.transfer_validation import validate_files
from core.analysis.errors import AnalysisError
from core.analysis.retries import failed_checks, retry_analysis
from core.analysis.services import start_run
from core.analysis.source_picker import source_choices
from core.analysis.tests.testing import file_source
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult, AnalysisRun
from core.models.usage_budget import UsageBudget
from core.parser_contract import MAX_BYTES, valid_region
from core.parsers import preview_slot, run_parser
from core.storage import open_private_file, original_exists, verify_file_contents
from core.tests.testing import EvidenceViewTestMixin
from document.analysis.deterministic import native_text
from document.analysis.transactions import add_transactions
from document.models import DocumentEvidence
from document.tests.test_statement import PAGE_WIDTH, statement_page, statement_pdf

X = (20, 59, 131, 274, 353, 457, 562)
ORDERS = (
    (
        "1",
        "2027-02-01",
        "2027-02-01/2027-02-28",
        "AP-12",
        "Harbor Plus",
        "Purchase",
        "-8.50",
    ),
    ("2", "2027-02-02", "", "AP-12", "Harbor Plus", "Installation", ""),
    (
        "3",
        "2027-03-01",
        "2027-03-01/2027-03-31",
        "AP-34",
        "Harbor Plus",
        "Renewal",
        "-8.50",
    ),
    ("4", "2027-03-05", "", "AP-34", "Harbor Plus", "Refund", "+8.50"),
    ("5", "2027-03-06", "", "AP-56", "", "Bundle of 2", "-9.50"),
    ("6", "2027-03-06", "", "AP-56", "Notebook", "Included item", "-3.50"),
)
BANK = (
    (
        "1",
        "2027-03-02",
        "2027-03-01",
        "AP-34",
        "Example Store",
        "Recurring charge",
        "-8.50",
    ),
    ("2", "2027-03-05", "", "AP-34", "Example Store", "Refund", "+8.50"),
    ("3", "2027-03-06", "", "AP-56", "Example Store", "Purchase", "-9.50"),
)


def order_page(rows=ORDERS, *, amount="Amount (CAD)", account="Shared"):
    columns = ("Line", "Date", "Service period", "Order", "Product", "Event", amount)
    cells = [(260, 700, "App order history")]
    if account:
        cells += [(20, 750, "Account:"), (131, 750, account)]
    for index, row in enumerate((columns, *rows)):
        cells.extend(
            (x, 670 - 20 * index, value)
            for x, value in zip(X, row, strict=True)
            if value
        )
    return cells


def documents(case):
    return [
        DocumentEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title=title,
            file=ContentFile(statement_pdf(page), name=title + ".pdf"),
        )
        for title, page in (
            ("Store orders", order_page()),
            ("Bank record", statement_page(BANK, period="March 2027")),
        )
    ]


def compare(page=None, bank=BANK):
    return native_text(
        [
            file_source(statement_pdf(page or order_page())),
            file_source(statement_pdf(statement_page(bank, period="March 2027"))),
        ],
        {},
    )


class OrderLayoutTests(SimpleTestCase):
    def test_distinct_events_and_missing_bundle_item_against_the_original_regions(self):
        report = compare()
        orders, bank = report["items"]
        # Even though native text contains the values, no complete event is
        # present as a line in this deliberately column-first text stream.
        self.assertIn("Harbor Plus", orders["text"])
        self.assertNotIn(" ".join(ORDERS[2]), orders["text"])
        self.assertIn("statement", orders)
        self.assertEqual(report["outcome"], "partial")
        table = orders["statement"]
        self.assertEqual(table["fields"][0]["value"]["text"], "Shared")
        self.assertEqual(table["unit"], "CAD")
        rows = orders["transactions"]["entries"]
        self.assertEqual(len(rows), len(ORDERS))
        for index, (expected, line, entry) in enumerate(
            zip(ORDERS, table["rows"], rows, strict=True), 1
        ):
            self.assertEqual(tuple(c["text"] if c else "" for c in line), expected)
            self.assertEqual(entry["date"], expected[1])
            self.assertEqual(entry["reference"], expected[3])
            self.assertEqual(entry["currency"], "CAD")
            self.assertEqual(entry["line_object"], line[0]["object"])
            for x, cell in zip(X, line, strict=True):
                if cell:
                    self.assertTrue(valid_region(cell["region"]))
                    left, top, _, bottom = cell["region"]
                    self.assertAlmostEqual(PAGE_WIDTH * left, x, delta=3)
                    self.assertLess(792 * top, 122 + 20 * index)
                    self.assertGreater(792 * bottom, 121 + 20 * index)
        first, install, renewal, refund, bill, part = rows
        self.assertEqual(first["kind"], "Purchase")
        self.assertIsNone(install["amount"])
        self.assertIn("Installation", install["context"])
        self.assertEqual(renewal["period"], ["2027-03-01", "2027-03-31"])
        self.assertEqual(renewal["kind"], "Renewal")
        self.assertEqual(refund["amount"], "+8.50")
        self.assertEqual(refund["kind"], "Refund")
        self.assertIn("1 of 2", str(bill["issues"]))
        self.assertIn("Included", part["context"])
        for i, entry in enumerate((renewal, refund, bill)):
            other = bank["transactions"]["entries"][i]
            reason = (
                "Possible same refund" if entry is refund else "Possible same payment"
            )
            target = entry["comparisons"][reason]
            self.assertEqual(
                target,
                {"item": 2, "line": other["line"], "object": other["line_object"]},
            )
            self.assertEqual(
                other["comparisons"][reason]["object"],
                entry["line_object"],
            )
        for entry in (first, install, part):
            self.assertNotIn("comparisons", entry)
        for page in report["items"]:
            self.assertNotIn("total", page["transactions"])

    def test_unknown_sign_currency_event_or_date_cannot_make_a_link(self):
        valid = ("1", *ORDERS[2][1:])
        for col, invalid in (
            (1, "2027-02-31"),
            (1, "2027-03-02"),
            (3, "AP-**"),
            (3, "Different"),
            (5, "Activity"),
            (5, "Refund"),
            (6, "+8.50"),
            (6, "-8.500"),
            (6, "-8.40"),
        ):
            row = list(valid)
            row[col] = invalid
            with self.subTest(row=row):
                item = compare(order_page([row]))["items"][0]
                self.assertNotIn("comparisons", item["transactions"]["entries"][0])
                self.assertEqual(item["statement"]["rows"][0][col]["text"], invalid)
        for heading in ("Amount (USD)", "Amount ($)", "Amount"):
            item = compare(order_page([valid], amount=heading))["items"][0]
            self.assertNotIn("comparisons", item["transactions"]["entries"][0])
        for bad in ("Invoice", "Transfer", "Total"):
            row = (*BANK[0][:-2], bad, "-8.50")
            item = compare(order_page([valid]), [row])["items"][0]
            self.assertNotIn("comparisons", item["transactions"]["entries"][0])

    def test_incomplete_or_conflicting_renewal_period_stays_literal(self):
        for period in ("", "2027-04-01/2027-03-31", "2027-02-31/2027-03-20", "March"):
            row = ("1", "2027-03-01", period, *ORDERS[2][3:])
            report = compare(order_page([row], account="***12"))
            self.assertEqual(report["outcome"], "partial")
            orders = report["items"][0]
            self.assertEqual(orders["statement"]["fields"][0]["value"]["text"], "***12")
            self.assertEqual(
                (orders["statement"]["rows"][0][2] or {}).get("text", ""), period
            )
            entry = orders["transactions"]["entries"][0]
            self.assertIsNone(entry["period"])
            self.assertIn("period", str(entry["issues"]))

    def test_no_arbitrary_choice_between_copies_or_repeated_bank_rows(self):
        duplicate = ("4", *BANK[0][1:])
        run = compare(bank=(*BANK, duplicate))
        orders, bank = run["items"]
        for entry in (
            orders["transactions"]["entries"][2],
            bank["transactions"]["entries"][0],
            bank["transactions"]["entries"][3],
        ):
            self.assertIn("Multiple possible", str(entry["issues"]))
            self.assertNotIn("Possible same payment", entry.get("comparisons", {}))
        raw = statement_pdf(order_page())
        copies = native_text(
            [
                file_source(raw),
                file_source(raw),
                file_source(statement_pdf(statement_page(BANK, period="March 2027"))),
            ],
            {},
        )["items"]
        for item in copies[:2]:
            self.assertTrue(item["transactions"]["duplicate_document"])
            self.assertNotIn("Possible same payment", str(item))
        self.assertNotIn("Possible same refund", str(copies[-1]))

    def test_only_complete_distinct_items_on_the_same_page_explain_a_bundle(self):
        extra = (
            "7",
            "2027-03-06",
            "",
            "AP-56",
            "Notebook Plus",
            "Included item",
            "-6.00",
        )
        self.assertEqual(compare(order_page([*ORDERS, extra]))["outcome"], "complete")
        for item in (
            ("7", *ORDERS[-1][1:]),
            ("7", "2027-03-07", *extra[2:]),
            ("7", *extra[1:3], "AP-12", *extra[4:]),
        ):
            self.assertEqual(compare(order_page([*ORDERS, item]))["outcome"], "partial")
        report = native_text(
            [file_source(statement_pdf(order_page(), order_page([extra])))], {}
        )
        self.assertIn("1 of 2", str(report["items"][0]["transactions"]))
        self.assertIn("No unique bill", str(report["items"][1]["transactions"]))

    def test_missing_account_stays_unresolved(self):
        report = compare(order_page(ORDERS[:4], account=""))
        self.assertEqual(report["outcome"], "partial")
        self.assertIn(
            "No store account label", str(report["items"][0]["statement"]["issues"])
        )

    def test_renamed_headings_and_misaligned_amounts_keep_searchable_text_only(self):
        for old, new, shift in (
            ("Product", "Merchant", 0),
            ("Service period", "Validity", 0),
            ("+8.50", "+8.50", 9),
        ):
            altered = [
                (x + shift, y, new) if value == old else (x, y, value)
                for x, y, value in order_page()
            ]
            report = compare(altered)
            self.assertEqual(report["outcome"], "partial")
            app = report["items"][0]
            self.assertIn("Harbor Plus", app["text"])
            self.assertNotIn("statement", app)
            self.assertNotIn("transactions", app)
            self.assertEqual(report["items"][1]["transactions"]["version"], "1")


@override_settings(PANDECT_AIRGAP=True)
class OrderReviewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.orders, self.bank = documents(self.case)

    def start(self, role="editor", statement=None):
        return start_run(
            self.users[role],
            self.case.pk,
            "native_text",
            [
                {"kind": "document", "id": str(doc.pk)}
                for doc in (self.orders, statement or self.bank)
            ],
        )[0]

    def test_compare_times_offers_only_bank_rows_and_checks_both_originals(self):
        run = self.start()
        process_run(run.pk)
        self.login("editor")
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        result = run.result
        url = reverse("core:evidence:compare_times", args=[self.case.pk, result.pk])
        order, bank = result.data["items"]
        purchase = f"0.{order['transactions']['entries'][0]['line_object']}"
        charge = f"1.{bank['transactions']['entries'][0]['line_object']}"
        picker = self.client.get(url, {"rows": charge})
        self.assertContains(picker, "Example Store")
        self.assertNotContains(picker, "Harbor Plus")
        self.assertNotContains(self.client.get(detail, {"finding": 1}), url)
        self.assertContains(
            self.client.get(detail, {"finding": 2}), f"{url}?rows={charge}"
        )
        invalid = self.client.get(url, {"rows": purchase, "zone": "UTC", "minutes": 5})
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("rows", invalid.context["form"].errors)
        (self.media_root / self.orders.file.name).write_bytes(b"changed")
        self.assertEqual(self.client.get(url, {"rows": charge}).status_code, 404)

    def test_saved_review_does_not_imply_activity(self):
        self.login("editor")
        with (
            patch("core.analysis.gateway.GatewayClient.request") as gateway,
            patch("requests.Session.send") as http,
            patch("socket.getaddrinfo") as dns,
            self.assertLogs("core.background.analysis", level="INFO") as logs,
        ):
            run = self.start()
            process_run(run.pk)
        gateway.assert_not_called()
        http.assert_not_called()
        dns.assert_not_called()
        for private in ("AP-34", "Harbor Plus", "8.50"):
            self.assertNotIn(private, str(logs.output))
        run.refresh_from_db()
        self.assertEqual(run.status, "partial")
        self.login("viewer")
        view = self.client.get(
            reverse("core:analysis:detail", args=[self.case.pk, run.pk]), {"finding": 1}
        )
        for text in (
            "App order history",
            "Possible same payment",
            "1 of 2",
            "who used the app",
            "Compare item 2, line 1",
        ):
            self.assertContains(view, text)
        self.assertEqual(run.method_version, "8")
        original = unescape(
            re.search(
                r'href="([^"]*statement_cell=[^"]+)"><span>2027-03-01/',
                view.text,
            )[1]
        )
        self.assertContains(self.client.get(original), "Marked on page 1")
        wrong = original.replace(str(self.orders.pk), str(self.bank.pk))
        self.assertNotContains(self.client.get(wrong), "marked-image-preview")
        args = [self.case.pk, run.pk]
        detail = reverse("core:analysis:detail", args=args)
        download = reverse("core:analysis:download", args=args)
        export = self.client.get(download)
        self.assertIn("no-store", export["Cache-Control"])
        data = json.loads(export.content)
        self.assertEqual(data["result"]["items"], run.result.data["items"])
        self.assertEqual(
            [item["sha256"] for item in data["inputs"]],
            [self.orders.sha256, self.bank.sha256],
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for role in ("viewer", "outsider"):
            self.login(role)
            for url in (detail, original, download):
                self.assertEqual(self.client.get(url).status_code, 404)
        self.login("owner")
        set_evidence_archive(
            self.users["owner"], self.case.pk, "document", self.bank.pk, archived=True
        )
        self.assertNotContains(self.client.get(detail), "Harbor Plus")
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_case_and_worker_permissions_and_revocation(self):
        for role in ("viewer", "outsider"):
            with self.assertRaises((Http404, PermissionDenied)):
                self.start(role)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        with self.assertRaises(Http404):
            self.start(statement=documents(self.other_case)[1])
        pending = self.start()
        running = self.start()

        def revoke(*args, **kwargs):
            parsed = run_parser(*args, **kwargs)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return parsed

        with patch("document.analysis.deterministic.run_parser", side_effect=revoke):
            self.assertEqual(process_run(running.pk), "access_removed")
            self.assertEqual(process_run(pending.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.exists())

    def test_parser_interruption_retry_and_checksum(self):
        original = self.start()
        damaged = self.start()
        with (
            patch(
                "document.analysis.deterministic.run_parser",
                side_effect=AnalysisError("parser_timeout"),
            ),
            patch("requests.Session.send") as http,
        ):
            self.assertEqual(process_run(original.pk), "parser_timeout")
        http.assert_not_called()
        self.assertFalse(AnalysisResult.objects.exists())
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, original.pk
        )
        self.assertTrue(created, error)
        process_run(retry.pk)
        process_run(retry.pk)
        self.assertEqual(AnalysisResult.objects.count(), 1)
        self.assertEqual(original.inputs, retry.inputs)
        self.assertIn("Possible same refund", str(retry.result.data))
        DocumentEvidence.objects.filter(pk=self.bank.pk).update(sha256="0" * 64)
        self.assertEqual(process_run(damaged.pk), "source_changed")
        self.assertEqual(
            retry_analysis(self.users["owner"], self.case.pk, retry.pk)[2],
            "source_changed",
        )
        self.login("owner")
        self.assertEqual(
            self.client.get(
                reverse("core:analysis:download", args=[self.case.pk, retry.pk])
            ).status_code,
            404,
        )

    def test_changed_order_or_bank_row_withholds_comparisons_on_both_pages(self):
        run = self.start()
        process_run(run.pk)
        saved = run.result.data
        order, bank = saved["items"]
        self.login("viewer")
        url = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        for obj, k, bad in (
            (order["statement"]["rows"][2][2], "text", "2027-02-01/2027-02-10"),
            (bank["statement"]["rows"][0][-1], "text", "-100.00"),
            (
                order["transactions"]["entries"][2]["comparisons"][
                    "Possible same payment"
                ],
                "item",
                1,
            ),
        ):
            old = obj[k]
            obj[k] = bad
            AnalysisResult.objects.filter(run=run).update(data=saved)
            obj[k] = old
            for page in (1, 2):
                view = self.client.get(url, {"finding": page})
                self.assertContains(view, "saved transaction review is unavailable")
                self.assertNotContains(view, "Possible same payment")

    def open_document(self, key):
        for source in DocumentEvidence.objects.filter(case=self.case):
            if graph_file_id("document.documentevidence", source.pk) == key:
                return source.file.open("rb")
        self.fail("Unexpected PDF")

    def test_case_import_rechecks_order_and_bank_regions_against_staged_originals(self):
        run = self.start()
        process_run(run.pk)
        graph, _ = capture(self.case)
        validate_files(graph, self.open_document)
        with DiskRecords.open(16 * 1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate_files(large, self.open_document)
        [result] = graph["records"]["core.analysisresult"]
        orders, bank = result["data"]["items"]
        period = orders["statement"]["rows"][2][2]
        charge = bank["statement"]["rows"][0][-1]
        match = orders["transactions"]["entries"][2]["comparisons"][
            "Possible same payment"
        ]
        for cell, key, value in (
            (period, "region", [0.1, 0.2, 0.4, 0.3]),
            (charge, "object", period["object"]),
            (charge, "text", "-1.50"),
            (match, "item", 1),
            (orders["values"], "Page", 2),
            (orders, "text", "Different native text"),
            (result["data"], "summary", "Payment confirmed"),
            (result["data"]["metrics"], "PDF pages", 300),
            (
                result["data"],
                "warnings",
                [*result["data"]["warnings"], "Payment confirmed"],
            ),
            (result["provenance"], "source_inputs", []),
            (result["provenance"], "method_version", "5"),
        ):
            old = cell[key]
            cell[key] = value
            with self.subTest(key=key), self.assertRaises(GraphError):
                validate_files(graph, self.open_document)
            cell[key] = old

    def test_import_preserves_positions_that_round_to_the_page_edge(self):
        cells = order_page()
        # Helvetica is not embedded. Measure the substitute font's left bearing
        # before placing the printed label slightly over the page edge.
        x, y, label = cells[1]
        control = native_text([file_source(statement_pdf(cells))], {})
        account = control["items"][0]["statement"]["fields"][0]["label"]
        bearing = round(account["region"][0] * PAGE_WIDTH - x, 2)
        cells[1] = (-bearing - 0.0001, y, label)
        doc = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Order history at the margin",
            file=ContentFile(statement_pdf(cells), name="margin.pdf"),
        )
        run, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(doc.pk)}],
        )
        process_run(run.pk)
        graph, _ = capture(self.case)
        [result] = graph["records"]["core.analysisresult"]
        field = result["data"]["items"][0]["statement"]["fields"][0]
        self.assertEqual(field["label"]["region"][0], 0)
        validate_files(graph, self.open_document)

    def test_import_checks_identical_order_results_without_reparsing(self):
        for role in ("editor", "owner"):
            process_run(self.start(role).pk)
        graph, _ = capture(self.case)
        first, second = graph["records"]["core.analysisresult"]
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["data"], second["data"])
        with DiskRecords.open(16 * 1024**2) as records:
            large, _ = capture(self.case, records=records)
            for package in (graph, large):
                with (
                    self.subTest(disk=package is large),
                    patch(
                        "document.analysis.deterministic.run_parser", wraps=run_parser
                    ) as parser,
                ):
                    validate_files(package, self.open_document)
                    self.assertEqual(parser.call_count, 2)
        run = next(
            row
            for row in graph["records"]["core.analysisrun"]
            if row["id"] == second["run_id"]
        )
        for obj, key, value in (
            (second["data"], "summary", "Another reported total"),
            (second["provenance"], "source_inputs", []),
            (run, "status", "failed"),
            (run, "parameters", {"_reprocessing": {"selected_sources": 2}}),
        ):
            with self.subTest(key=key), self.assertRaises(GraphError):
                old, obj[key] = obj[key], value
                try:
                    validate_files(graph, self.open_document)
                finally:
                    obj[key] = old

    def test_import_counts_different_document_orders_across_the_whole_package(self):
        process_run(self.start().pk)
        reverse_run, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [
                {"kind": "document", "id": str(doc.pk)}
                for doc in (self.bank, self.orders)
            ],
        )
        process_run(reverse_run.pk)
        size = self.orders.byte_size + self.bank.byte_size
        for name, limit in (("FILES", 4), ("BYTES", 2 * size)):
            with DiskRecords.open(16 * 1024**2) as records:
                package, _ = capture(
                    self.case, records=records if name == "BYTES" else None
                )
                setting = f"cases.transfer_validation.MAX_ORDER_REPLAY_{name}"
                with self.subTest(limit=name), patch(setting, limit):
                    validate_files(package, self.open_document)
                with (
                    self.subTest(over=name),
                    patch(setting, limit - 1),
                    patch(
                        "document.analysis.deterministic.run_parser", wraps=run_parser
                    ) as parser,
                ):
                    with self.assertRaises(TransferError) as failure:
                        validate_files(package, self.open_document)
                    self.assertEqual(failure.exception.code, "order_limit")
                    self.assertEqual(parser.call_count, 2)

        graph, _ = capture(self.case)
        with (
            patch("cases.transfer_validation.monotonic", return_value=0) as clock,
            patch(
                "document.analysis.deterministic.run_parser", wraps=run_parser
            ) as parser,
        ):

            def delayed_open(key):
                clock.return_value += 12
                return self.open_document(key)

            with self.assertRaises(TransferError) as failure:
                validate_files(graph, delayed_open)
            self.assertEqual(failure.exception.code, "order_limit")
            self.assertEqual(parser.call_count, 3)

    def test_import_checks_elapsed_time_before_each_parser_and_after_the_last(self):
        process_run(self.start().pk)
        graph, _ = capture(self.case)
        for stop in (1, 2):
            with (
                self.subTest(stop=stop),
                patch("cases.transfer_validation.monotonic", return_value=0) as clock,
                patch("document.analysis.deterministic.run_parser") as parser,
            ):

                def slow(*args, stop=stop, **kwargs):
                    parsed = run_parser(*args, **kwargs)
                    if parser.call_count == stop:
                        clock.return_value = 46
                    return parsed

                parser.side_effect = slow
                with self.assertRaises(TransferError) as failure:
                    validate_files(graph, self.open_document)
                self.assertEqual(failure.exception.code, "order_limit")
                self.assertEqual(parser.call_count, stop)

    def test_import_rejects_missing_review_or_omitted_competing_statement(self):
        page = statement_page(BANK, period="March 2027", footnote="* Second statement")
        another = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Other statement",
            file=ContentFile(statement_pdf(page), name="another.pdf"),
        )
        run, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [
                {"kind": "document", "id": str(s.pk)}
                for s in (self.orders, self.bank, another)
            ],
        )
        process_run(run.pk)
        graph, _ = capture(self.case)
        validate_files(graph, self.open_document)
        [result] = graph["records"]["core.analysisresult"]
        items = result["data"]["items"]
        self.assertIn("Multiple possible payment matches", str(items[0]))
        for item in items:
            item.pop("transactions")
        with self.subTest("stripped reviews"), self.assertRaises(GraphError):
            validate_files(graph, self.open_document)
        items[-1].pop("statement")
        add_transactions(items)
        self.assertIn("Possible same payment", str(items[0]))
        with self.subTest("omitted table"), self.assertRaises(GraphError):
            validate_files(graph, self.open_document)
        items.pop()
        with self.subTest("omitted page"), self.assertRaises(GraphError):
            validate_files(graph, self.open_document)

    def test_extraction_requires_originals_even_with_a_prior_version_selected(self):
        previous = self.start()
        process_run(previous.pk)
        original = f"document:{self.orders.pk}"
        derived = f"{original}:-:{previous.result.pk}"
        choices = source_choices(
            self.case,
            "native_text",
            evidence=("document", self.orders),
            selected=[derived],
        )
        with self.subTest("picker"):
            self.assertEqual(list(dict(choices)), [original])
        with self.subTest("retained selection"):
            self.assertEqual(choices.retained, [])
        with self.subTest("submission"), self.assertRaises(ValidationError):
            start_run(
                self.case.owner,
                self.case.pk,
                "native_text",
                [
                    {
                        "kind": "document",
                        "id": str(self.orders.pk),
                        "result_id": str(previous.result.pk),
                    }
                ],
            )
        self.assertIn(
            derived,
            dict(
                source_choices(
                    self.case, "entities", evidence=("document", self.orders)
                )
            ),
        )

    def test_reprocessed_order_report_preserves_selection_and_warning_on_import(self):
        selection = {"selected_sources": 1, "bounded_comparison": True}
        run, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(self.orders.pk)}],
            parameters={"_reprocessing": selection},
        )
        process_run(run.pk)
        self.assertEqual(
            run.result.data["metrics"]["reprocessing_selection"], selection
        )
        graph, _ = capture(self.case)
        validate_files(graph, self.open_document)

    def test_import_preserves_the_over_limit_skip(self):
        pages = [
            order_page(
                [(str(n), "", "", "", "", "", "") for n in range(start, start + 25)]
            )
            for start in range(1, 1001, 25)
        ]
        pages.append(order_page([("1001", "", "", "", "", "", "")]))
        source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Sparse report",
            file=ContentFile(statement_pdf(*pages), name="sparse.pdf"),
        )
        run, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(source.pk)}],
        )
        process_run(run.pk)
        self.assertIn("1,000", str(run.result.data["warnings"]))
        self.assertFalse(
            any("transactions" in item for item in run.result.data["items"])
        )
        graph, _ = capture(self.case)
        validate_files(graph, self.open_document)

    def test_same_size_storage_change_after_parsing_withholds_order_review(self):
        saved = self.start()
        process_run(saved.pk)
        pending = self.start()
        self.login("viewer")
        args = [self.case.pk, saved.pk]
        detail = reverse("core:analysis:detail", args=args)
        download = reverse("core:analysis:download", args=args)
        changed = False

        def read(record, case_id, **kwargs):
            if changed and record.pk == self.orders.pk:
                with open_private_file(record, case_id) as original:
                    return BytesIO(original.read().replace(b"AP-34", b"XX-34"))
            return open_private_file(record, case_id, **kwargs)

        def swap(*args, **kwargs):
            nonlocal changed
            value = run_parser(*args, **kwargs)
            changed = True
            return value

        with (
            patch("core.storage.open_private_file", side_effect=read),
            patch("document.analysis.deterministic.run_parser", side_effect=swap),
        ):
            status = process_run(pending.pk)
            with self.subTest("publication"):
                self.assertEqual(status, "source_changed")
                self.assertFalse(AnalysisResult.objects.filter(run=pending).exists())
            with self.subTest("inspection"):
                self.assertContains(self.client.get(detail), "Result withheld")
            with self.subTest("download"):
                self.assertEqual(self.client.get(download).status_code, 404)
            with self.subTest("retry"):
                self.assertEqual(
                    retry_analysis(self.users["owner"], self.case.pk, saved.pk)[2],
                    "source_changed",
                )

    def test_mixed_run_checks_only_contributing_files_when_opened(self):
        text = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Note",
            file=ContentFile(b"Independent source", name="extra.txt"),
        )
        run, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [
                {"kind": "document", "id": str(d.pk)}
                for d in (text, self.orders, self.bank)
            ],
        )
        process_run(run.pk)
        self.login("viewer")
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        with patch("core.storage.verify_file_contents") as verify:
            page = self.client.get(detail, {"finding": 2})
        self.assertContains(page, "Compare item 3, line 1")
        self.assertEqual(
            [c.args[0].pk for c in verify.call_args_list],
            [self.orders.pk, self.bank.pk],
        )
        graph, _ = capture(self.case)
        validate_files(graph, self.open_document)

    def verification_paths(self, run):
        self.login("viewer")
        return [
            reverse(f"core:analysis:{name}", args=[self.case.pk, run.pk])
            for name in ("detail", "download")
        ]

    def test_reads_recheck_viewer_access_after_waiting_for_the_originals(self):
        saved = self.start()
        process_run(saved.pk)
        viewer = self.users["viewer"]

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(case=self.case, user=viewer).delete()

        for url in self.verification_paths(saved):
            with (
                self.subTest(url=url),
                patch("core.storage.verify_file_contents", side_effect=revoke),
            ):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn(b"Harbor Plus", response.content)
            CaseMembership.objects.create(case=self.case, user=viewer, role="viewer")

    def test_reads_withhold_sources_archived_while_checking_the_originals(self):
        saved = self.start()
        process_run(saved.pk)

        def archive(*args, **kwargs):
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", self.bank.pk, archived=True
            )

        for url in self.verification_paths(saved):
            with (
                self.subTest(url=url),
                patch("core.storage.verify_file_contents", side_effect=archive),
            ):
                response = self.client.get(url)
                self.assertNotIn(b"Harbor Plus", response.content)
                if response.status_code != 404:
                    self.assertContains(response, "archived")
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", self.bank.pk, archived=False
            )

    def test_rechecking_access_does_not_probe_storage_twice(self):
        saved = self.start()
        process_run(saved.pk)
        for url in self.verification_paths(saved):
            with (
                self.subTest(url=url),
                patch(
                    "core.analysis.source_resolution.original_exists",
                    wraps=original_exists,
                ) as exists,
                patch(
                    "core.storage.verify_file_contents", wraps=verify_file_contents
                ) as verify,
            ):
                self.assertEqual(self.client.get(url).status_code, 200)
                self.assertEqual(verify.call_count, 2)
                self.assertEqual(exists.call_count, 2)

    def test_verification_has_one_shared_deadline_and_slot(self):
        saved = self.start()
        process_run(saved.pk)
        paths = self.verification_paths(saved)
        with (
            patch("core.parsers.PREVIEW_WAIT_SECONDS", 0),
            preview_slot(self.users["viewer"].pk, self.case.pk),
            patch("core.storage.verify_file_contents") as verify,
        ):
            for url in paths:
                with self.subTest("busy", url=url):
                    response = self.client.get(url)
                    self.assertContains(response, "busy", status_code=503)
                    self.assertNotIn(b"Harbor Plus", response.content)
            verify.assert_not_called()
        with patch("core.storage.verify_file_contents") as verify:
            self.assertEqual(self.client.get(paths[1]).status_code, 200)
            first, second = verify.call_args_list
            self.assertIsNotNone(first.kwargs["deadline"])
            self.assertEqual(first.kwargs["deadline"], second.kwargs["deadline"])
        with patch("core.storage.monotonic", return_value=float("inf")):
            for url in paths:
                response = self.client.get(url)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(b"Harbor Plus", response.content)

    def test_verification_caps_total_bytes_before_reading_any_file(self):
        saved = self.start()
        process_run(saved.pk)
        paths = self.verification_paths(saved)
        DocumentEvidence.objects.filter(pk=self.bank.pk).update(byte_size=MAX_BYTES)
        with patch("core.storage.verify_file_contents") as verify:
            for url in paths:
                with self.subTest(url=url):
                    response = self.client.get(url)
                    self.assertContains(response, "16 MiB", status_code=422)
                    self.assertNotIn(b"Harbor Plus", response.content)
            verify.assert_not_called()
        graph, _ = capture(self.case)
        with self.assertRaises(GraphError):
            validate_files(graph, self.open_document)

    def test_detail_and_download_share_the_same_verification_budget(self):
        run = self.start()
        process_run(run.pk)
        paths = self.verification_paths(run)
        with (
            patch("core.usage_budget.reserve_request", return_value=False) as reserve,
            patch("core.storage.verify_file_contents") as verify,
        ):
            for url in paths:
                with self.subTest(url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 429)
                    self.assertEqual(response["Retry-After"], "60")
                    self.assertNotIn(b"Harbor Plus", response.content)
                    reserve.assert_called_once_with(
                        "app-orders",
                        self.users["viewer"].pk,
                        self.case.pk,
                        installation_limit=144,
                        account_limit=36,
                        case_limit=72,
                        window=timedelta(minutes=1),
                    )
                    reserve.reset_mock()
            verify.assert_not_called()
        self.assertEqual(self.client.get(paths[1]).status_code, 200)

    def test_order_report_rejects_too_many_inputs_without_limiting_plain_text(self):
        choices = []
        for i in range(9):
            doc = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                title=f"Note {i}",
                file=ContentFile(f"Note {i}".encode(), name=f"note-{i}.txt"),
            )
            choices.append({"kind": "document", "id": str(doc.pk)})
        ordinary, _ = start_run(self.case.owner, self.case.pk, "native_text", choices)
        process_run(ordinary.pk)
        self.assertEqual(len(ordinary.result.data["items"]), 9)
        choices[0] = {"kind": "document", "id": str(self.orders.pk)}
        run, _ = start_run(self.case.owner, self.case.pk, "native_text", choices)
        with patch(
            "document.analysis.deterministic.run_parser", wraps=run_parser
        ) as parser:
            self.assertEqual(process_run(run.pk), "order_review_limit")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
        self.login("owner")
        url = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        with self.subTest("stop early"):
            parser.assert_called_once()
        with self.subTest("same selection"):
            self.assertNotContains(self.client.get(url), "Run again")
        with self.subTest("bulk"):
            self.assertFalse(failed_checks(self.case).filter(pk=run.pk).exists())
        with self.subTest("direct"):
            self.assertEqual(
                retry_analysis(self.case.owner, self.case.pk, run.pk)[2],
                "order_review_limit",
            )

    def test_failed_retry_counts_the_read_and_preserves_busy_guidance(self):
        saved = self.start()
        process_run(saved.pk)
        self.login("owner")
        url = reverse("core:analysis:retry", args=[self.case.pk, saved.pk])
        with patch("core.storage.monotonic", return_value=float("inf")):
            redirect = self.client.post(url)
        with self.subTest("charged despite timeout"):
            self.assertEqual(
                UsageBudget.objects.filter(
                    scope__startswith="app-orders-", used=1
                ).count(),
                3,
            )
        with self.subTest("busy"):
            page = self.client.get(redirect.url)
            self.assertContains(page, "Original verification is busy")
            self.assertNotContains(page, "The inputs changed")
        with patch("core.usage_budget.reserve_request", return_value=False):
            redirect = self.client.post(url)
        with self.subTest("retry later"):
            page = self.client.get(redirect.url)
            self.assertContains(page, "Try again in a minute.")
            self.assertNotContains(page, "The inputs changed")
        self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())

    def test_retry_rechecks_permission_after_interactive_verification(self):
        saved = self.start()
        process_run(saved.pk)

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()

        with (
            patch("core.storage.verify_file_contents", side_effect=revoke),
            self.assertRaises(Http404),
        ):
            retry_analysis(self.users["editor"], self.case.pk, saved.pk)
        self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())

    def test_retry_cannot_queue_after_the_editor_is_deactivated(self):
        saved = self.start()
        process_run(saved.pk)
        editor = self.users["editor"]

        def deactivate(*args, **kwargs):
            type(editor).objects.filter(pk=editor.pk).update(is_active=False)

        with (
            patch("core.storage.verify_file_contents", side_effect=deactivate),
            self.assertRaises(PermissionDenied),
        ):
            retry_analysis(editor, self.case.pk, saved.pk)
        self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())

    def test_verification_failure_cannot_reopen_a_revoked_case(self):
        saved = self.start()
        process_run(saved.pk)
        detail, _ = self.verification_paths(saved)

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            raise AnalysisError("source_changed")

        with patch("core.storage.verify_file_contents", side_effect=revoke):
            self.assertEqual(self.client.get(detail).status_code, 404)

    def test_case_restore_retains_separate_sources_and_version(self):
        run = self.start()
        process_run(run.pk)
        result = run.result
        graph, files = capture(self.case)
        self.case.delete()
        restored = insert(
            graph, self.users["outsider"], "Orders", {r["id"]: r["key"] for r in files}
        )
        saved = AnalysisResult.objects.get(case=restored, pk=result.pk)
        self.assertEqual(saved.data, result.data)
        self.assertEqual(
            [p["transactions"]["version"] for p in saved.data["items"]], ["2", "2"]
        )
