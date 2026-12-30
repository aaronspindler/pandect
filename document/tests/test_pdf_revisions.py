"""Compare ten generated invoice pairs, including #105's real saved citations."""

import re
from base64 import b64encode
from hashlib import sha256
from io import BytesIO
from itertools import combinations
from unittest.mock import patch

import pypdf
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from core import parsers
from core.analysis.errors import AnalysisError
from core.analysis.retries import retry_analysis
from core.analysis.services import start_run
from core.analysis.sources import Source
from core.analysis.tests.testing import mock_worker_operation
from core.analysis.worker import process_run
from core.evidence.queries import get_evidence
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult
from core.tests.testing import EvidenceViewTestMixin
from document.analysis.comparison import compare
from document.models import DocumentEvidence
from document.tests import pdf_revisions
from document.tests.test_analysis import pdf_bytes
from document.tests.test_comparison import extract


def save(writer):
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def update(raw, amount=None):
    writer = PdfWriter(BytesIO(raw), incremental=True)
    if amount:
        stream = writer.pages[0]["/Contents"]
        stream.set_data(stream.get_data().replace(b"420", amount) + b"\n")
    else:
        writer.add_metadata({"/Title": "Synthetic invoice"})
    return save(writer)


def invoices():
    a = pdf_bytes("Net to pay by Fri is CAD 420.")
    d = pdf_bytes("Net to pay by Fri is CAD 480.")
    return a, update(a, b"480"), update(a, b"450"), d, update(d)


def trial(*files, report=b""):
    with patch.object(parsers, "__file__", pdf_revisions.__file__):
        return parsers.run_parser(
            "document",
            b"".join(files) + report,
            options={"sizes": list(map(len, files))},
        )


class StructuralTests(SimpleTestCase):
    def test_selected_pair_then_branches_and_an_independent_export(self):
        a, b, c, d, e = files = invoices()
        self.assertEqual(trial(b, a)["links"], [[1, 0]])
        result = trial(*files)
        self.assertEqual(result["parser"], f"pypdf {pypdf.__version__}")
        self.assertEqual(result["links"], [[0, 1], [0, 2], [3, 4]])
        self.assertEqual(len(set(files)), 5)
        # Independent inspection using the actual byte positions in each file.
        manual = []
        for i, j in combinations(range(len(files)), 2):
            earlier, later = sorted((i, j), key=lambda n: len(files[n]))
            parent, child = files[earlier], files[later]
            if len(child) > len(parent) and child[: len(parent)] == parent:
                parent_xref = parent.index(b"\nxref\n") + 1
                self.assertIn(f"/Prev {parent_xref}\n".encode(), child[len(parent) :])
                manual.append([earlier, later])
        self.assertEqual(manual, result["links"])
        for raw, source in zip(files, result["originals"], strict=True):
            self.assertEqual(source["sha256"], sha256(raw).hexdigest())
            self.assertEqual(source["bytes"], len(raw))
            self.assertEqual(source["xref"], int(raw.splitlines()[-2]))
        for parent, child in manual:
            source = result["originals"][child]
            self.assertEqual(source["boundary"], len(files[parent]))
            self.assertEqual(source["previous"], result["originals"][parent]["xref"])
            self.assertEqual(source["replaced"], 1 if child == 4 else 5)
        self.assertEqual(trial(b, c, d)["links"], [])
        self.assertEqual(trial(a, a, b)["links"], [])
        self.assertEqual(trial(d, b)["links"], [])
        # A changed content stream can still yield the same native text.
        invisible = update(a, b"420")
        self.assertEqual(trial(a, invisible)["originals"][1]["replaced"], 5)
        self.assertEqual(
            parsers.run_parser("document", a)["pages"],
            parsers.run_parser("document", invisible)["pages"],
        )

    def test_second_update_stays_unresolved_even_when_both_readers_succeed(self):
        a, b, *_ = invoices()
        later = update(b)
        self.assertTrue(later.startswith(b))

        def page(raw):
            text = parsers.run_parser("document", raw)["pages"][0]["text"]
            preview = parsers.run_parser(
                "document_preview", raw, options={"render": True}
            )
            return text, preview["image"]

        text_a, image_a = page(a)
        text_b, image_b = page(b)
        self.assertIn("CAD 420", text_a)
        self.assertIn("CAD 480", text_b)
        self.assertNotEqual(image_a, image_b)
        # Qualify the decision again if a reader upgrade changes this observation.
        self.assertEqual(page(later), (text_a, image_b))
        with self.assertRaises(AnalysisError):
            trial(a, b, later)

    def test_dangling_page_stream_invalidates_a_metadata_only_pair(self):
        *_, d, e = invoices()
        for reference in (b"9 0 R", b"5 1 R", b"2 0 R"):
            with self.subTest(reference=reference), self.assertRaises(AnalysisError):
                trial(
                    *(
                        raw.replace(b"/Contents 5 0 R", b"/Contents " + reference)
                        for raw in (d, e)
                    )
                )

    def test_unsupported_structure_withholds_the_whole_selection(self):
        a, b, _, d, _ = invoices()
        parent = a.splitlines()[-2]
        current = b.splitlines()[-2]
        for name, bad in {
            "missing boundary": a + b"garbage",
            "ambiguous boundary": a + b"\nstartxref\n0\n%%EOF\n",
            "concatenation": a + d,
            "embedded marker": pdf_bytes("%%EOF"),
            "invalid pointer": b.replace(b"/Prev " + parent, b"/Prev 999"),
            "cycle": b.replace(b"/Prev " + parent, b"/Prev " + current),
            "wrong object": b.replace(b"/Index [ 5", b"/Index [ 4"),
            "wrong offset": b.replace(b"0000000015", b"0000000014"),
            "false length": b.replace(b"/Length 61", b"/Length 60"),
            "broken stream": b.replace(b">>\nstream\nx", b">>\nstream\n!"),
            "missing EOF": b[:-6],
            "encrypted": pdf_bytes("Invoice", encrypted=True),
            "too large": a.ljust(pdf_revisions.PDF_LIMIT + 1),
        }.items():
            with self.subTest(name=name), self.assertRaises(AnalysisError) as caught:
                trial(a, b, bad)
            self.assertEqual(caught.exception.code, "malformed_input")
        with self.assertRaises(AnalysisError):
            trial(*invoices(), d)


def placeholder():
    """A zero-filled space for testing range arithmetic. Never actually signed."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    sig = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Sig"),
                NameObject("/Contents"): ByteStringObject(bytes(16)),
                NameObject("/ByteRange"): ArrayObject(
                    NumberObject(n) for n in (0, 10000001, 10000002, 10000003)
                ),
            }
        )
    )
    field = DictionaryObject(
        {NameObject("/FT"): NameObject("/Sig"), NameObject("/V"): sig}
    )
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): ArrayObject([field])}
    )
    data = save(writer)
    first = data.index(b"<" + b"0" * 32 + b">")
    second = first + 34
    ranges = f"0 {first:08} {second:08} {len(data) - second:08}"
    raw = data.replace(b"0 10000001 10000002 10000003", ranges.encode())
    return raw, ranges, raw[:first] + raw[second:]


def xml_report(data, *, ranges=None, status="total-passed"):
    """Generated ETSI report fields, no real signer, trust service or validator."""
    digest = b64encode(sha256(data).digest()).decode()
    claim = f"""<SignersDocument><DigestAlgAndValue>
    <ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/>
    <ds:DigestValue>{digest}</ds:DigestValue></DigestAlgAndValue></SignersDocument>"""
    if ranges:
        claim = f"""<SignatureAttributes><MessageDigest Signed="true">
        <Digest>{digest}</Digest></MessageDigest><ByteRange>{ranges}</ByteRange></SignatureAttributes>"""
    return f"""<ValidationReport xmlns="http://uri.etsi.org/19102/v1.4.1#"
      xmlns:ds="http://www.w3.org/2000/09/xmldsig#"
      xmlns:x="http://uri.etsi.org/01903/v1.3.2#"><SignatureValidationReport>
    <ValidationConstraintsEvaluationReport><SignatureValidationPolicy>
      <SignaturePolicyIdentifier><x:SignaturePolicyImplied/></SignaturePolicyIdentifier>
      <PolicyName>Fixture policy</PolicyName>
    </SignatureValidationPolicy></ValidationConstraintsEvaluationReport>
    <ValidationTimeInfo><ValidationTime>2026-03-02T12:30:00Z</ValidationTime>
      <BestSignatureTime><POETime>2026-03-01T12:00:00Z</POETime>
      <TypeOfProof>urn:etsi:019102:poetype:validation</TypeOfProof></BestSignatureTime>
    </ValidationTimeInfo>{claim}
    <SignatureValidationStatus><MainIndication>urn:etsi:019102:mainindication:{status}</MainIndication>
    </SignatureValidationStatus></SignatureValidationReport></ValidationReport>""".encode()


class ReportTests(SimpleTestCase):
    def test_document_match_applies_only_to_one_revision(self):
        a, b, _, d, _ = invoices()
        xml = xml_report(a)
        result = trial(a, report=xml)["report"]
        self.assertEqual(result["sha256"], sha256(xml).hexdigest())
        self.assertEqual(result["matched"], "document bytes")
        self.assertEqual(result["policy"], "Fixture policy")
        self.assertEqual(result["validation_time"], "2026-03-02T12:30:00Z")
        self.assertEqual(
            result["indication"], "urn:etsi:019102:mainindication:total-passed"
        )
        self.assertEqual(
            result["document_digest"], b64encode(sha256(a).digest()).decode()
        )
        self.assertIsNone(result["byte_range"])
        for other in (b, d):
            self.assertIsNone(trial(other, report=xml)["report"]["matched"])
        unknown = trial(a, report=xml_report(a, status="indeterminate"))["report"]
        self.assertEqual(unknown["matched"], "document bytes")
        self.assertEqual(
            unknown["indication"], "urn:etsi:019102:mainindication:indeterminate"
        )
        self.assertIsNone(
            trial(a, report=xml.replace(b"#sha256", b"#other"))["report"]["matched"]
        )
        missing = re.sub(
            rb"<SignersDocument>.*?</SignersDocument>", b"", xml, flags=re.S
        )
        self.assertIsNone(trial(a, report=missing)["report"]["matched"])

    def test_excluded_gap_and_later_edits_never_inherit_a_status(self):
        raw, ranges, covered = placeholder()
        xml = xml_report(covered, ranges=ranges)
        result = trial(raw, report=xml)["report"]
        self.assertEqual(result["matched"], "reported byte ranges")
        self.assertEqual(result["byte_range"], ranges)
        self.assertIsNone(result["document_digest"])
        # The same reported ranges can match a different whole file.
        other_gap = raw.replace(b"<" + b"0" * 32 + b">", b"<" + b"1" * 32 + b">")
        self.assertNotEqual(raw, other_gap)
        self.assertEqual(
            trial(other_gap, report=xml)["report"]["matched"], "reported byte ranges"
        )
        for other in (update(raw), raw.replace(b"(pypdf)", b"(other)")):
            self.assertIsNone(trial(other, report=xml)["report"]["matched"])
        for altered in (
            xml_report(raw, ranges=ranges),
            xml.replace(b'Signed="true"', b'Signed="false"'),
            xml.replace(
                b"<SignatureAttributes>", b"<SignersDocument/><SignatureAttributes>"
            ),
            xml_report(covered, ranges="0 1 2 3"),
            xml.replace(b"00000340", b"0000034_0"),
            re.sub(rb"<MessageDigest.*?</MessageDigest>", b"", xml, flags=re.S),
        ):
            self.assertIsNone(trial(raw, report=altered)["report"]["matched"])

    def test_refuse_ambiguous_or_unbounded_reports_without_retrieval(self):
        a = invoices()[0]
        xml = xml_report(a)
        for malformed in (
            xml.replace(b"<PolicyName>", b"<PolicyName>Other</PolicyName><PolicyName>"),
            xml.replace(
                b"</ValidationReport>",
                b"<SignatureValidationReport/></ValidationReport>",
            ),
            xml.replace(b"v1.4.1#", b"unknown#"),
            b'<!DOCTYPE x [<!ENTITY test SYSTEM "https://invalid.test/">]>' + xml,
            xml[:-2],
            xml.replace(b"<PolicyName>", b"<x/>" * 129 + b"<PolicyName>"),
            xml.ljust(pdf_revisions.XML_LIMIT + 1),
        ):
            with self.assertRaises(AnalysisError) as caught:
                trial(a, report=malformed)
            self.assertEqual(caught.exception.code, "malformed_input")


@override_settings(PANDECT_AIRGAP=True)
class RetainedRevisionTests(EvidenceViewTestMixin, TestCase):
    def start(self, *choices, role="editor"):
        return start_run(
            self.users[role], self.case.pk, "document_comparison", list(choices)
        )[0]

    def test_all_ten_wording_comparisons_cite_the_selected_versions(self):
        sources = [
            extract(self.case, label, content=raw)
            for label, raw in zip("ABCDE", invoices(), strict=True)
        ]
        verified = [
            parsers.read_source(Source(str(doc.pk), "document", doc))[0]
            for doc, _ in sources
        ]
        observed = trial(*verified)
        self.assertEqual(
            [item["sha256"] for item in observed["originals"]],
            [doc.sha256 for doc, _ in sources],
        )
        self.assertEqual(len({doc.pk for doc, _ in sources}), 5)
        shared, changed = [], []
        with patch("core.analysis.gateway.GatewayClient.request") as transfer:
            for (first, left), (second, right) in combinations(sources, 2):
                run = self.start(left, right)
                self.assertEqual(process_run(run.pk), str(run.result.pk))
                self.assertFalse(run.external_processing)
                (item,) = run.result.data["items"]
                for anchor, choice in zip(item["anchors"], (left, right), strict=True):
                    self.assertEqual(anchor["derived_result_id"], choice["result_id"])
                    self.assertEqual(
                        anchor["extraction_ranges"][0]["original_anchors"][0]["page"], 1
                    )
                pair = first.title + second.title
                if item["label"] == "Shared wording":
                    shared.append(pair)
                else:
                    self.assertEqual(item["label"], "Possible wording change")
                    changed.append(pair)
        transfer.assert_not_called()
        self.assertEqual(shared, ["BD", "BE", "DE"])
        self.assertEqual(changed, ["AB", "AC", "AD", "AE", "BC", "CD", "CE"])

    def setUp(self):
        super().setUp()
        self.a, self.b, *_ = invoices()

    def test_report_is_a_separate_authorized_original(self):
        doc, _ = extract(self.case, "A", content=self.a)
        xml = xml_report(self.a)
        report = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Supplied validation",
            file=ContentFile(xml, name="report.xml"),
        )

        def selected(case_id, role="owner"):
            case = get_case_for_verified_user(self.users[role].pk, case_id, edit=True)
            data = []
            for pk in (doc.pk, report.pk):
                source = get_evidence(case, "document", pk)
                if source.is_archived:
                    raise Http404
                data.append(parsers.read_source(Source(str(pk), "document", source))[0])
            return trial(data[0], report=data[1])

        self.assertEqual(
            selected(self.case.pk, "editor")["report"]["sha256"], report.sha256
        )
        with self.assertRaises(Http404):
            selected(self.other_case.pk, "outsider")
        with self.assertRaises(PermissionDenied):
            selected(self.case.pk, "viewer")
        self.login("viewer")
        response = self.client.get(self.url("download", report, kind="document"))
        self.assertEqual(b"".join(response.streaming_content), xml)
        set_evidence_archive(
            self.case.owner, self.case.pk, "document", report.pk, archived=True
        )
        with self.assertRaises(Http404):
            selected(self.case.pk)

    def pair(self):
        self.first, a = extract(self.case, "A", content=self.a)
        self.second, b = extract(self.case, "B", content=self.b)
        return self.start(a, b)

    def process(self, run, after_decode=None):
        # Run the trial inside the #105 worker lifecycle.
        def review(sources, parameters):
            verified = [
                parsers.read_source(s, maximum=pdf_revisions.PDF_LIMIT)[0]
                for s in sources
            ]
            result = trial(*verified)
            output = compare(sources, parameters)
            output["metrics"]["Structural links"] = len(result["links"])
            if after_decode:
                after_decode()
            return output

        with mock_worker_operation(run, review):
            return process_run(run.pk)

    def test_archive_during_comparison_withholds_everything(self):
        run = self.pair()

        def archive():
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", self.second.pk, archived=True
            )

        self.assertEqual(self.process(run, archive), "source_archived")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def test_changed_storage_blocks_comparison(self):
        run = self.pair()
        with self.first.file.storage.open(self.first.file.name, "wb") as original:
            original.write(invoices()[3])
        self.assertEqual(self.process(run), "source_changed")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def test_replaced_source_blocks_publication(self):
        run = self.pair()

        def replace():
            DocumentEvidence.objects.filter(pk=self.first.pk).update(
                sha256=self.second.sha256
            )

        self.assertEqual(self.process(run, replace), "source_changed")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def test_revocation_then_authorized_retry_publishes_once(self):
        run = self.pair()

        def revoke():
            CaseMembership.objects.get(
                case=self.case, user=self.users["editor"]
            ).delete()

        self.assertEqual(self.process(run, revoke), "access_removed")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
        retry, created, issue = retry_analysis(self.case.owner, self.case.pk, run.pk)
        self.assertTrue(created, issue)
        self.assertEqual(retry.inputs, run.inputs)
        self.assertEqual(self.process(retry), str(retry.result.pk))
        self.assertEqual(self.process(retry), "complete")
        self.assertEqual(AnalysisResult.objects.filter(run=retry).count(), 1)
        self.assertEqual(retry.result.data["metrics"]["Structural links"], 1)
