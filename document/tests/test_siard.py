"""Qualification of the generated invoice study. No production SIARD support."""

import json
import re
import subprocess
from hashlib import sha256
from unittest.mock import patch
from zipfile import ZIP_DEFLATED

from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from core import parsers
from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.evidence.queries import get_evidence
from core.evidence.retention import set_evidence_archive
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from document.tests.siard_archive import INVOICES, LIMIT, PAYMENTS
from document.tests.siard_study import (
    FOREIGN,
    HEADER,
    csv_delivery,
    follow,
    inspect_archive,
    members,
    pack,
    review,
)

# One-based physical record pairs, including the two indistinguishable R9 rows.
EXPECTED = {"pairs": [(1, 1), (1, 2), (2, 3), (1, 6)], "nulls": [4], "orphans": [5]}
SOURCE = "content/schema1/table2/table2.xml"


class InvoiceStudyTests(SimpleTestCase):
    def test_supplied_keys_and_reversible_proposal(self):
        raw = pack(members())
        archive = inspect_archive(raw)
        self.assertEqual(archive["sha256"], sha256(raw).hexdigest())
        self.assertEqual(archive["version"], "2.2")
        self.assertEqual(archive["missing"], [])
        self.assertEqual(archive["extra"], [])
        tables = archive["tables"]
        self.assertEqual(tables[PAYMENTS]["path"], SOURCE)
        self.assertEqual(tables[PAYMENTS]["primary"], [])
        self.assertIsNone(tables["Legacy.Invoices"]["rows"])
        self.assertEqual(tables["Legacy.Invoices"]["declared"], 1)
        self.assertEqual(tables[INVOICES]["external"], [[1, "c4"]])
        for private in ("Withheld memo", "missing.bin", "outside/"):
            self.assertNotIn(private, json.dumps(archive))
        for delivery in (archive, csv_delivery()):
            rows = delivery["tables"]
            self.assertEqual(rows[INVOICES]["rows"][0]["number"], "0007")
            self.assertEqual(rows[PAYMENTS]["rows"][1]["paid_chf"], "12.50")
            self.assertEqual(rows[PAYMENTS]["rows"][0], rows[PAYMENTS]["rows"][5])
            self.assertEqual(follow(delivery), EXPECTED)
            proposal = follow(delivery, number_only=True)
            self.assertEqual(len(proposal["pairs"]), 10)
            self.assertLessEqual(set(EXPECTED["pairs"]), set(proposal["pairs"]))
            self.assertEqual(len(set(proposal["pairs"]) - set(EXPECTED["pairs"])), 6)
            self.assertEqual(follow(delivery), EXPECTED)

    def test_exact_read_only_destinations(self):
        html = review()
        for anchor in re.findall(r'href="#([^"]+)"', html):
            self.assertEqual(html.count(f'id="{anchor}"'), 1)
        for method in ("CSV", "SIARD"):
            for invoice, payment in EXPECTED["pairs"]:
                self.assertIn(f'href="#{method}-Ledger.Invoices-{invoice}"', html)
                self.assertIn(f'href="#{method}-Ledger.Payments-{payment}"', html)
        self.assertIn("c4 · paid_chf <b>12.50</b>", html)
        self.assertNotIn("Withheld memo", html)

    def test_empty_is_distinct_from_missing_or_conflicting(self):
        files = members()
        files[SOURCE] = re.sub(rb"<row>.*</row>", b"", files[SOURCE])
        self.assertIsNone(follow(inspect_archive(pack(files))))
        files[HEADER] = files[HEADER].replace(b"<rows>6", b"<rows>0")
        empty = inspect_archive(pack(files, ZIP_DEFLATED))
        self.assertEqual(follow(empty), {"pairs": [], "nulls": [], "orphans": []})
        del files[SOURCE]
        incomplete = inspect_archive(pack(files))
        self.assertEqual(incomplete["missing"], [SOURCE])
        self.assertIsNone(incomplete["tables"][PAYMENTS]["rows"])
        self.assertIsNone(follow(incomplete))

    def test_no_fallback_to_names_or_ambiguous_keys(self):
        files = members()
        for old, new in (
            (FOREIGN.encode(), b""),
            (b">Ledger</referencedSchema>", b">Legacy</referencedSchema>"),
            (b">account</column>", b">receipt</column>"),
        ):
            changed = {HEADER: files[HEADER].replace(old, new)}
            self.assertIsNone(follow(inspect_archive(pack(files | changed))))
        delivery = csv_delivery()
        del delivery["tables"][PAYMENTS]["references"]
        self.assertIsNone(follow(delivery))
        invoices = "content/schema1/table1/table1.xml"
        files[invoices] = files[invoices].replace(b">B</c1>", b">A</c1>")
        self.assertIsNone(follow(inspect_archive(pack(files))))

    def test_ambiguous_declarations_do_not_supply_links(self):
        files = members()
        for old, replacement in (
            (
                b"<column>account</column>",
                b"<column>account</column><column>receipt</column>",
            ),
            (
                b"<referenced>number",
                b"<referenced>company</referenced><referenced>number",
            ),
            (b"<columns>", b"<columns><column><type>VARCHAR(32)</type></column>"),
            (
                b"<name>number</name><type>VARCHAR(32)",
                b"<name>number</name><type>INTEGER",
            ),
            (b"<type>VARCHAR(32)", b"<type>INTEGER</type><type>VARCHAR(32)"),
        ):
            changed = files[HEADER].replace(old, replacement, 1)
            with (
                self.subTest(replacement=replacement),
                self.assertRaises(AnalysisError),
            ):
                inspect_archive(pack(files | {HEADER: changed}))

    def test_reject_unsafe_unsupported_or_excessive_inputs(self):
        files = members()
        head = files[HEADER]
        row = files[SOURCE]
        for change in (
            {"../escape": b""},
            {"/absolute": b""},
            {"header/metadata.xsd": b"x" * 65537},
            {key: b"x" * 65536 for key in files if key.endswith(".xsd")},
            {HEADER: head.replace(b"<rows>6", b"<rows>65")},
            {HEADER: head.replace(b"<rows>6", b"<rows>6</rows><rows>7")},
            {HEADER: head.replace(b'2.2"', b'2.1"')},
            {HEADER: head.replace(b"schema1", b"../schema")},
            {HEADER: b'<!DOCTYPE x SYSTEM "https://example.invalid/">' + head},
            {
                HEADER: head.replace(
                    b"<schemas>", b"<x>" * 13 + b"</x>" * 13 + b"<schemas>"
                )
            },
            {HEADER: head.replace(b"<schemas>", b"<x/>" * 1024 + b"<schemas>")},
            {SOURCE: row.replace(b"</table>", b"<row/>" * 59 + b"</table>")},
            {SOURCE: row.replace(b"<c1>", b'<c1 file="file:///example">')},
            {SOURCE: row.replace(b"<c1>R9", b"<c1>" + b"a" * 65)},
            {SOURCE: row[:-1]},
        ):
            with (
                self.subTest(path=next(iter(change))),
                self.assertRaises(AnalysisError) as caught,
            ):
                inspect_archive(pack(files | change, ZIP_DEFLATED))
            self.assertEqual(caught.exception.code, "malformed_input")
        with self.assertRaises(AnalysisError):
            inspect_archive(pack(files) + b"x" * LIMIT)


@override_settings(PANDECT_AIRGAP=True)
class InvoiceScopeTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.item = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic ledger",
            file=SimpleUploadedFile("ledger.siard", pack(members())),
        )

    def trial(self, role, *, case=None, after_decode=None):
        def current():
            scope = get_case_for_verified_user(
                self.users[role].pk, (case or self.case).pk, edit=True
            )
            item = get_evidence(scope, "document", self.item.pk)
            if item.is_archived:
                raise Http404
            return item

        raw, sha = parsers.read_source(
            Source(str(self.item.pk), "document", current()), maximum=LIMIT
        )
        result = inspect_archive(raw)
        if after_decode:
            after_decode()
        self.assertEqual(current().sha256, sha)
        self.assertEqual(result["sha256"], sha)
        return follow(result)

    def test_membership_and_archive_checked_again_before_return(self):
        with self.assertRaises(PermissionDenied):
            self.trial("viewer")
        with self.assertRaises(Http404):
            self.trial("outsider")
        with self.assertRaises(Http404):
            self.trial("outsider", case=self.other_case)

        def archive(state=True):
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "document",
                self.item.pk,
                archived=state,
            )

        with self.assertRaises(Http404):
            self.trial("owner", after_decode=archive)
        with self.assertRaises(Http404):
            self.trial("owner")
        archive(False)
        self.assertEqual(self.trial("owner"), EXPECTED)
        membership = CaseMembership.objects.get(
            case=self.case, user=self.users["editor"]
        )
        with self.assertRaises(Http404):
            self.trial("editor", after_decode=membership.delete)
        with self.assertRaises(Http404):
            self.trial("editor")
        self.login("viewer")
        response = self.client.get(self.url("download", self.item, kind="document"))
        self.assertEqual(b"".join(response.streaming_content), pack(members()))

    def test_interruption_discards_output_and_explicit_retry_is_stable(self):
        communicate = subprocess.Popen.communicate

        def interrupt(process, *args, **kwargs):
            if "timeout" in kwargs:
                raise subprocess.TimeoutExpired("synthetic", 0.25)
            return communicate(process, *args, **kwargs)

        with (
            patch.object(parsers, "PARSER_SECONDS", -1),
            patch.object(subprocess.Popen, "communicate", interrupt),
            self.assertRaises(AnalysisError) as caught,
        ):
            self.trial("editor")
        self.assertEqual(caught.exception.code, "parser_timeout")
        for _ in range(2):
            self.assertEqual(self.trial("editor"), EXPECTED)
        self.assertEqual(DocumentEvidence.objects.count(), 1)
