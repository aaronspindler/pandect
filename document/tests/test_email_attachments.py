"""Compare exact retained bytes without publishing attachment content."""

import base64
import hashlib
from email.message import EmailMessage
from email.policy import SMTP
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from audio.models import AudioEvidence
from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from cases.transfer_archive import TransferError
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError, graph_file_id
from cases.transfer_validation import validate_files
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.retries import retry_analysis, start_failed_retries
from core.analysis.services import cancel_run, start_run
from core.analysis.worker import process_run
from core.case_search.material import rows
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisReportIndex, AnalysisResult, AnalysisRun
from core.parsers import run_parser
from core.storage import open_private_file
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from document.tests.test_email import email_message, manifest_email
from image.models import ImageEvidence

RECEIPT = b"item,amount\r\nbook,10.00\r\n"
CHANGED = RECEIPT.replace(b"10.", b"90.")
ENCODED = base64.b64encode(RECEIPT)


def mail(*parts):
    message = email_message()
    message.set_content("See the receipt.")
    for name, content in parts:
        message.add_attachment(content, maintype="text", subtype="csv", filename=name)
    return message.as_bytes(policy=SMTP)


class AttachmentParserTests(SimpleTestCase):
    def parse(self, content):
        return run_parser("email_attachments", content)

    def test_decodes_only_complete_original_bytes(self):
        content = mail(("receipt.csv", RECEIPT), ("receipt.csv", CHANGED))
        parsed = self.parse(content)
        self.assertIn("email", parsed["version"])
        self.assertNotIn("book", str(parsed))
        self.assertNotIn(ENCODED.decode(), str(parsed))
        self.assertEqual(
            parsed["parts"],
            [
                {
                    "path": str(n),
                    "filename": "receipt.csv",
                    "type": "text/csv",
                    "encoding": "base64",
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
                for n, data in enumerate((RECEIPT, CHANGED), 2)
            ],
        )

    def test_malformed_payload_and_unclear_headers_never_report_a_digest(self):
        original = mail(("receipt.csv", RECEIPT))
        encoding = b"Content-Transfer-Encoding: base64"
        for before, after, reason in (
            (ENCODED, b"!" + ENCODED, "Base64"),
            (ENCODED, ENCODED.rstrip(b"="), "Base64"),
            (ENCODED, b"YR==", "Base64"),  # Nonzero padding bits.
            (ENCODED, b"YWJj" * 20, "Base64"),
            (ENCODED, ENCODED + b"YQ==", "Base64"),
            (ENCODED, b"", "empty"),
            (encoding + b"\r\n", b"", "encoding"),
            (encoding, encoding.replace(b"base64", b"8bit"), "Base64"),
            (encoding, encoding + b"\r\n" + encoding, "ambiguous"),
            (encoding, encoding + b"\r\nContent-Encoding: gzip", "compressed"),
            (b"text/csv", b'text/csv; name="other.csv"', "conflict"),
            (b'filename="receipt.csv"', b'filename=""', "name"),
            (b"attachment;", b"inline;", "attachment"),
        ):
            with self.subTest(after=after):
                content = (
                    original.replace(before + b"\r\n", after + b"\r\n")
                    if before == ENCODED
                    else original.replace(before, after)
                )
                (part,) = self.parse(content)["parts"]
                self.assertIn(reason, part["reason"])
                self.assertNotIn("sha256", part)
                self.assertNotIn("size", part)

    def test_skipped_paths_match_inventory_and_forwarded_contents_stay_hidden(self):
        content = manifest_email()
        parsed = self.parse(content)
        self.assertEqual([p["path"] for p in parsed["parts"]], ["1.2", "2", "3", "4"])
        self.assertIn("nested", parsed["parts"][0]["reason"])
        self.assertIn("container", parsed["parts"][2]["reason"])
        self.assertNotIn("hidden.txt", str(parsed))
        self.assertNotIn("Private notes", str(parsed))

    def test_nested_multipart_and_broken_end_do_not_establish_a_match(self):
        child = EmailMessage()
        child.set_content("Inner body")
        child.add_attachment(
            RECEIPT, maintype="text", subtype="csv", filename="inner.csv"
        )
        outer = email_message()
        outer.make_mixed()
        outer.attach(child)
        parts = self.parse(outer.as_bytes(policy=SMTP))["parts"]
        self.assertTrue(any(p["path"] == "1.2" for p in parts))
        self.assertTrue(all("sha256" not in p for p in parts))
        incomplete = mail(("receipt.csv", RECEIPT)).rsplit(b"\r\n--", 1)[0]
        (part,) = self.parse(incomplete)["parts"]
        self.assertIn("damaged", part["reason"])
        self.assertNotIn("sha256", part)

    def test_names_stay_inert_and_flag_confusing_spelling(self):
        filename = "résumé\u202e.pdf.exe"
        first, second = self.parse(
            mail((filename, RECEIPT), ("<b>test</b>.csv", RECEIPT))
        )["parts"]
        self.assertEqual(first["filename"], "résumé\\u202e.pdf.exe")
        self.assertIn("direction", first["warning"])
        self.assertIn("extensions", first["warning"])
        self.assertEqual(second["filename"], "<b>test</b>.csv")
        self.assertNotIn("warning", second)
        self.assertEqual(first["sha256"], second["sha256"])

    def test_limit_applies_to_decoded_bytes_before_hashing(self):
        limit = 4 * 1024 * 1024
        parts = self.parse(
            mail(("large.bin", b"x" * (limit + 1)), ("small.csv", RECEIPT))
        )["parts"]
        self.assertIn("4 MiB", parts[0]["reason"])
        self.assertNotIn("sha256", parts[0])
        self.assertEqual(parts[1]["size"], len(RECEIPT))
        (part,) = self.parse(mail(("maximum.bin", b"x" * limit)))["parts"]
        self.assertEqual(part["size"], limit)


@override_settings(PANDECT_AIRGAP=True)
class AttachmentComparisonTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.target = self.document("receipt.csv", RECEIPT)
        self.original = mail(("receipt.csv", RECEIPT))
        self.email = self.document("first.EML", self.original)

    def document(self, name, data, *, case=None):
        case = case or self.case
        return DocumentEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title=name,
            file=ContentFile(data, name=name),
        )

    def start(self, *documents, role="editor", token=None):
        return start_run(
            self.users[role],
            self.case.pk,
            "email_attachments",
            [{"kind": "document", "id": str(d.pk)} for d in documents],
            submission_id=token,
        )[0]

    def urls(self, run):
        return [
            reverse(f"core:analysis:{name}", args=[self.case.pk, run.pk])
            for name in ("detail", "download")
        ]

    def test_four_examples_and_damaged_message_without_followups(self):
        originals = [
            self.email,
            self.document("second.eml", mail(("scan-7.csv", RECEIPT))),
            self.document("third.eml", mail(("receipt.csv", CHANGED))),
            self.document("fourth.eml", mail(("scan-7.csv", CHANGED))),
            self.document("bad.eml", self.original.replace(ENCODED, b"!" + ENCODED)),
        ]
        self.assertEqual(len({o.sha256 for o in originals}), 5)
        token = uuid4()
        run = self.start(*originals, self.target, token=token)
        self.assertEqual(self.start(*originals, self.target, token=token), run)
        with (
            patch("core.analysis.gateway.GatewayClient.request") as provider,
            patch("core.case_search.indexing.changed") as index,
        ):
            self.assertEqual(process_run(run.pk), str(run.result.pk))
        provider.assert_not_called()
        index.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "partial", run.error_code)
        self.assertEqual(process_run(run.pk), "partial")
        self.assertFalse(run.external_processing)
        result = run.result
        self.assertEqual(result.provenance["source_inputs"], run.inputs)
        self.assertFalse(AnalysisReportIndex.objects.filter(result=result).exists())
        self.assertFalse(result.passages.exists())
        self.assertFalse(result.findings.exists())
        self.assertFalse(rows(self.case, "report", "").filter(pk=result.pk).exists())
        self.assertEqual(AnalysisRun.objects.count(), 1)
        self.assertEqual(DocumentEvidence.objects.count(), 6)
        self.assertEqual(
            result.data["metrics"],
            {
                "Selected emails": 5,
                "Matching attachments": 2,
                "Different attachments": 2,
                "Parts withheld": 1,
                "Emails withheld": 0,
            },
        )
        items = result.data["items"]
        self.assertEqual(
            [i["label"] for i in items],
            ["Matching attachment"] * 2
            + ["Different attachment"] * 2
            + ["Part withheld"],
        )
        for n, (item, email) in enumerate(zip(items, originals, strict=True)):
            self.assertEqual(
                item["source_ids"], [run.inputs[n]["id"], run.inputs[-1]["id"]]
            )
            self.assertEqual(item["anchors"][0]["email_part"], "2")
            values = item["values"]
            self.assertEqual(values["Email SHA-256"], email.sha256)
            self.assertEqual(values["File SHA-256"], self.target.sha256)
            self.assertEqual(
                values["Reported name"], "scan-7.csv" if n % 2 else "receipt.csv"
            )
            if n < 4:
                self.assertEqual(
                    values["Attachment SHA-256"],
                    hashlib.sha256(RECEIPT if n < 2 else CHANGED).hexdigest(),
                )
            else:
                self.assertNotIn("Attachment SHA-256", values)
                self.assertNotIn("Decoded bytes", values)
        self.login("viewer")
        detail, export = self.urls(run)
        page = self.client.get(detail)
        self.assertContains(page, "Matching attachment")
        self.assertContains(page, "Invalid or noncanonical Base64")
        self.assertContains(page, self.url("detail", self.target, "document"))
        self.assertContains(
            page, self.url("detail", self.email, "document") + "?email_part=2"
        )
        self.assertContains(page, self.target.sha256)
        self.assertNotContains(page, "book,10.00")
        saved = self.client.get(export)
        self.assertIn("no-store", saved["Cache-Control"])
        self.assertNotIn(ENCODED, saved.content)
        self.assertNotIn(b"book,10.00", saved.content)

    def test_failed_page_checks_pins_without_storage_and_worker_checks_bytes(self):
        saved = self.start(self.target, self.email)
        changed = self.start(self.target, self.email)
        AnalysisRun.objects.filter(pk__in=[saved.pk, changed.pk]).update(
            status="failed", finished_at=timezone.now()
        )
        changed.inputs[1]["sha256"] = "0" * 64
        AnalysisRun.objects.filter(pk=changed.pk).update(inputs=changed.inputs)
        batch, _ = start_failed_retries(
            self.users["editor"],
            self.case.pk,
            submission_id=uuid4(),
            after_batch_id=None,
        )
        with (
            patch("core.analysis.source_resolution.original_exists") as exists,
            patch("core.storage.open_private_file", wraps=open_private_file) as opened,
        ):
            self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
            self.assertEqual((exists.call_count, opened.call_count), (0, 0))
        batch.refresh_from_db()
        self.assertEqual((batch.queued_runs, batch.unavailable_sources), (1, 1))
        self.assertFalse(AnalysisRun.objects.filter(previous_run=changed).exists())
        retry = AnalysisRun.objects.get(previous_run=saved)
        self.assertEqual(retry.inputs, saved.inputs)
        with patch("core.storage.open_private_file", return_value=BytesIO(CHANGED)):
            self.assertEqual(process_run(retry.pk), "source_changed")
        self.assertFalse(AnalysisResult.objects.exists())

    def open_file(self, key):
        for item in DocumentEvidence.objects.filter(case=self.case):
            if graph_file_id("document.documentevidence", item.pk) == key:
                return item.file.open("rb")
        self.fail("Unknown original")

    def test_import_rechecks_identical_names_against_the_exact_mime_part(self):
        mixed = self.document(
            "mixed.eml", mail(("same.csv", CHANGED), ("same.csv", RECEIPT))
        )
        run = self.start(self.target, mixed)
        process_run(run.pk)
        graph, _ = capture(self.case)
        validate_files(graph, self.open_file)
        (result,) = graph["records"]["core.analysisresult"]
        different, matching = result["data"]["items"]
        for row, key, replacement in (
            (different, "label", "Matching attachment"),
            (matching["anchors"][0], "email_part", "2"),
            (matching["values"], "Attachment SHA-256", "1" * 64),
            (result["provenance"], "method_version", "2"),
        ):
            previous = row[key]
            row[key] = replacement
            with self.subTest(field=key), self.assertRaises(GraphError):
                validate_files(graph, self.open_file)
            row[key] = previous

    def test_replay_is_bounded_deduplicated_and_handles_archived_history(self):
        source = self.email
        for _ in range(2):
            run = self.start(self.target, source)
            self.assertEqual(process_run(run.pk), str(run.result.pk))
        set_evidence_archive(
            self.case.owner, self.case.pk, "document", source.pk, archived=True
        )
        graph, _ = capture(self.case)
        with patch(
            "document.analysis.attachments.run_parser", wraps=run_parser
        ) as reader:
            validate_files(graph, self.open_file)
            reader.assert_called_once()
        with DiskRecords.open(16 * 1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate_files(large, self.open_file)
        for name in ("MAX_REFERENCE_FILES", "MAX_REFERENCE_BYTES", "REFERENCE_SECONDS"):
            with (
                self.subTest(name=name),
                patch("cases.transfer_validation." + name, 0),
                self.assertRaises(TransferError) as limited,
            ):
                validate_files(graph, self.open_file)
            self.assertEqual(limited.exception.code, "reference_limit")
        with self.assertRaises(GraphError):
            validate_files(graph, lambda key: BytesIO(b"changed"))
        graph["records"]["document.documentevidence"] = []
        validate_files(
            graph, lambda key: self.fail("Missing sources remain unavailable")
        )

    def test_case_transfer_preserves_the_report_without_indexing_it(self):
        run = self.start(self.target, self.email)
        process_run(run.pk)
        result = run.result
        graph, files = capture(self.case)
        self.case.delete()
        restored = insert(
            graph,
            self.users["outsider"],
            "Imported example",
            {row["id"]: row["key"] for row in files},
        )
        report = AnalysisResult.objects.get(case=restored, pk=result.pk)
        self.assertEqual(report.data, result.data)
        self.assertFalse(AnalysisReportIndex.objects.filter(result=report).exists())
        self.assertFalse(report.findings.exists())

    def test_same_names_distinct_parts_and_separate_acquisitions(self):
        content = mail(("same.csv", CHANGED), ("same.csv", RECEIPT))
        left = self.document("left.eml", content)
        right = self.document("right.eml", content)
        run = self.start(self.target, left, right)
        process_run(run.pk)
        self.assertEqual(process_run(run.pk), "complete")
        items = run.result.data["items"]
        self.assertEqual([x["values"]["MIME part"] for x in items], ["2", "3"] * 2)
        self.assertEqual(
            [x["label"] for x in items],
            ["Different attachment", "Matching attachment"] * 2,
        )
        self.assertNotEqual(items[1]["source_ids"], items[3]["source_ids"])
        self.login("viewer")
        page = self.client.get(
            self.url("detail", right, "document"), {"email_part": "3"}
        )
        self.assertContains(page, 'id="email-part-3"')
        self.assertContains(page, "Cited part 3")
        self.assertNotContains(page, "Cited part 2")
        self.assertNotContains(page, "book,10.00")
        rerun, created, error = retry_analysis(
            self.users["owner"], self.case.pk, run.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(rerun.previous_run_id, run.pk)
        self.assertEqual(rerun.inputs, run.inputs)
        process_run(rerun.pk)
        self.assertEqual(rerun.result.data, run.result.data)
        self.assertEqual(AnalysisResult.objects.count(), 2)

    def test_selection_is_case_scoped_bounded_and_local(self):
        for role in ("viewer", "outsider"):
            with self.assertRaises((PermissionDenied, Http404)):
                self.start(self.target, self.email, role=role)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        other = self.document("outside.eml", self.original, case=self.other_case)
        with self.assertRaises(Http404):
            self.start(self.target, other)
        other_file = self.document("other.csv", RECEIPT)
        for bad in [
            (self.target,),
            (self.email,),
            (self.target, other_file, self.email),
            (self.target, self.email, self.email),
        ]:
            with self.assertRaises(ValidationError):
                self.start(*bad)
        with (
            self.settings(
                PANDECT_ANALYSIS_MAX_BYTES=self.target.byte_size
                + self.email.byte_size
                - 1
            ),
            self.assertRaisesMessage(ValidationError, "comparison size"),
        ):
            self.start(self.target, self.email)
        self.login("editor")
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        with (
            self.settings(PANDECT_AIRGAP=False),
            patch("core.analysis.submission_views.related_sources") as hosted,
        ):
            response = self.client.post(
                chooser,
                {
                    "browse_sources": "search",
                    "q": "first",
                    "operation": "email_attachments",
                },
            )
        hosted.assert_not_called()
        self.assertContains(response, "Email · first.EML")
        self.assertNotContains(response, "outside.eml")
        self.assertFalse(AnalysisRun.objects.exists())

    def test_cited_part_opens_even_when_the_body_exceeds_the_text_limit(self):
        content = self.original.replace(
            b"See the receipt.", b"x" * (2 * 1024 * 1024 + 1)
        )
        email = self.document("long.eml", content)
        run = self.start(self.target, email)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        self.assertEqual(run.result.data["metrics"]["Matching attachments"], 1)
        self.login("viewer")
        url = self.url("detail", email, "document")
        self.assertContains(self.client.get(url), "exceeds the 2 MiB reading limit")
        cited = self.client.get(url, {"email_part": "2"})
        self.assertContains(cited, "Cited part 2")
        self.assertContains(cited, "Read email text")
        missing = self.client.get(url, {"email_part": "999"})
        self.assertContains(missing, "The cited part is unavailable")

    def test_original_images_audio_and_eight_emails_share_the_same_limits(self):
        for model, kind in ((ImageEvidence, "image"), (AudioEvidence, "audio")):
            with self.subTest(kind=kind):
                # The comparison reads file bytes without decoding the target.
                item = model.objects.create(
                    case=self.case,
                    uploaded_by=self.case.owner,
                    title="Retained file",
                    file=ContentFile(RECEIPT, name=f"copy.{kind}"),
                )
                run, _ = start_run(
                    self.users["editor"],
                    self.case.pk,
                    "email_attachments",
                    [
                        {"kind": kind, "id": str(item.pk)},
                        {"kind": "document", "id": str(self.email.pk)},
                    ],
                )
                process_run(run.pk)
                self.assertEqual(
                    run.result.data["items"][0]["label"], "Matching attachment"
                )
        emails = [self.document(f"{i}.eml", self.original) for i in range(9)]
        self.start(self.target, *emails[:8])
        with patch("core.analysis.source_resolution.original_exists") as exists:
            with self.assertRaisesMessage(ValidationError, "1–8"):
                self.start(self.target, *emails)
            exists.assert_not_called()
        oversized = self.document("large.dat", b"x" * (4 * 1024 * 1024 + 1))
        with self.assertRaisesMessage(ValidationError, "up to 4 MiB"):
            self.start(oversized, self.email)

    def test_pinned_selection_detects_a_changed_reference_before_parsing_or_retry(self):
        run = self.start(self.target, self.email)
        run.inputs[1]["sha256"] = "0" * 64
        AnalysisRun.objects.filter(pk=run.pk).update(inputs=run.inputs)
        with patch("document.analysis.attachments.run_parser") as parser:
            self.assertEqual(process_run(run.pk), "source_changed")
            parser.assert_not_called()
        self.assertEqual(
            retry_analysis(self.users["owner"], self.case.pk, run.pk)[2],
            "source_changed",
        )
        self.assertFalse(AnalysisResult.objects.exists())

    def test_no_attachment_and_malformed_message_are_different(self):
        ordinary = self.document("body.eml", mail())
        missing = self.document("lost.eml", b"no email here")
        run = self.start(self.target, ordinary, missing)
        process_run(run.pk)
        self.assertEqual(process_run(run.pk), "partial")
        self.assertEqual(
            [x["label"] for x in run.result.data["items"]],
            ["No attachment listed", "Email withheld"],
        )
        self.assertEqual(run.result.data["metrics"]["Emails withheld"], 1)

    def test_interruption_publishes_nothing_and_retry_starts_again(self):
        peer = self.document("another.eml", self.original)
        run = self.start(self.target, self.email, peer)
        first = run_parser("email_attachments", self.original)
        with patch(
            "document.analysis.attachments.run_parser",
            side_effect=[first, AnalysisError("parser_timeout")],
        ):
            self.assertEqual(process_run(run.pk), "parser_timeout")
        self.assertFalse(AnalysisResult.objects.exists())
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, run.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(retry.inputs, run.inputs)
        self.assertEqual(process_run(retry.pk), str(retry.result.pk))
        self.assertEqual(retry.result.data["metrics"]["Matching attachments"], 2)
        self.assertEqual(AnalysisResult.objects.count(), 1)

    def test_revocation_and_cancellation_stop_work(self):
        before = self.start(self.target, self.email)
        during = self.start(self.target, self.email)
        cancel = self.start(self.target, self.email)
        cancel_run(self.users["editor"], self.case.pk, cancel.pk)
        self.assertEqual(process_run(cancel.pk), "cancelled")

        def revoke(*args):
            parsed = run_parser(*args)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return parsed

        with patch(
            "document.analysis.attachments.run_parser", side_effect=revoke
        ) as parser:
            self.assertEqual(process_run(during.pk), "access_removed")
            self.assertEqual(process_run(before.pk), "access_removed")
            parser.assert_called_once()
        self.assertFalse(AnalysisResult.objects.exists())

    def test_review_and_download_recheck_access_after_success_and_failure(self):
        saved = self.start(self.target, self.email)
        process_run(saved.pk)
        self.login("viewer")
        viewer = self.users["viewer"]
        reader = self.url("detail", self.email, "document") + "?email_part=2"

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(case=self.case, user=viewer).delete()
            if fail:
                raise OSError
            return open_private_file(*args, **kwargs)

        for url in [*self.urls(saved), reader]:
            for fail in (False, True):
                with (
                    self.subTest(url=url, fail=fail),
                    patch("core.storage.open_private_file", side_effect=revoke),
                ):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn(b"receipt.csv", response.content)
                CaseMembership.objects.create(
                    case=self.case, user=viewer, role="viewer"
                )

    def test_disabling_the_editor_during_final_verification_blocks_publication(self):
        run = self.start(self.target, self.email)
        actor = self.users["editor"]
        reads = []

        def deactivate(record, case_id, **kwargs):
            reads.append((record.pk, kwargs.get("deadline")))
            if len(reads) == 4:
                actor.is_active = False
                actor.save(update_fields=["is_active"])
            return open_private_file(record, case_id, **kwargs)

        with patch("core.storage.open_private_file", side_effect=deactivate):
            self.assertEqual(process_run(run.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.exists())
        self.assertIsNotNone(reads[-1][1])
        self.assertEqual(reads[-1][1], reads[-2][1])

    def test_retry_and_report_recheck_active_sources_after_read(self):
        saved = self.start(self.target, self.email)
        process_run(saved.pk)
        self.login("owner")
        actor = self.users["editor"]

        def archive(record, case_id, **kwargs):
            if record.pk == self.email.pk:
                set_evidence_archive(
                    self.case.owner, case_id, "document", record.pk, archived=True
                )
            return open_private_file(record, case_id, **kwargs)

        for url in self.urls(saved):
            with (
                self.subTest(url=url),
                patch("core.storage.open_private_file", side_effect=archive),
            ):
                self.assertNotIn(b"Matching attachment", self.client.get(url).content)
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", self.email.pk, archived=False
            )

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(case=self.case, user=actor).delete()
            return open_private_file(*args, **kwargs)

        with (
            patch("core.storage.open_private_file", side_effect=revoke),
            self.assertRaises(Http404),
        ):
            retry_analysis(actor, self.case.pk, saved.pk)
        self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())

    def test_only_bounded_checks_run_on_interactive_review_and_retry(self):
        saved = self.start(self.target, self.email)
        process_run(saved.pk)
        self.login("owner")
        detail, download = self.urls(saved)
        with (
            patch("core.analysis.source_resolution.original_exists") as exists,
            patch("core.storage.open_private_file", wraps=open_private_file) as opened,
        ):
            with patch(
                "document.analysis.attachments.reserve_request", return_value=False
            ):
                for url in (detail, download):
                    response = self.client.get(url)
                    self.assertContains(
                        response, "Try again in a minute", status_code=429
                    )
                    self.assertEqual(response["Retry-After"], "60")
                    self.assertNotIn(b"receipt.csv", response.content)
                self.assertEqual(
                    retry_analysis(self.case.owner, self.case.pk, saved.pk)[2],
                    "original_review_rate_limit",
                )
            with patch(
                "document.analysis.attachments.preview_slot",
                side_effect=AnalysisError("preview_busy"),
            ):
                for url in (detail, download):
                    self.assertContains(
                        self.client.get(url), "Try again shortly", status_code=503
                    )
            opened.assert_not_called()
            self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())
            for url in (detail, download):
                opened.reset_mock()
                self.assertEqual(self.client.get(url).status_code, 200)
                first, second = opened.call_args_list
                self.assertIsNotNone(first.kwargs["deadline"])
                self.assertEqual(first.kwargs["deadline"], second.kwargs["deadline"])
            opened.reset_mock()
            retry, created, error = retry_analysis(
                self.case.owner, self.case.pk, saved.pk
            )
            self.assertTrue(created, error)
            self.assertEqual(retry.inputs, saved.inputs)
            self.assertEqual(opened.call_count, len(saved.inputs))
            exists.assert_not_called()

    def test_archive_between_verification_and_retry_lock_prevents_dispatch(self):
        saved = self.start(self.target, self.email)
        process_run(saved.pk)

        def archive(*args, **kwargs):
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", self.target.pk, archived=True
            )
            return get_case_for_verified_user(*args, **kwargs)

        with patch(
            "core.analysis.retries.get_case_for_verified_user", side_effect=archive
        ):
            self.assertEqual(
                retry_analysis(self.case.owner, self.case.pk, saved.pk)[2],
                "source_archived",
            )
        self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())

    def test_storage_change_blocks_publication_review_and_retry(self):
        saved = self.start(self.target, self.email)
        process_run(saved.pk)
        interrupted = self.start(self.target, self.email)
        self.login("viewer")
        detail, export = self.urls(saved)

        changed = False
        sizes = []

        class TargetStream(BytesIO):
            def read(self, size=-1):
                sizes.append(size)
                return super().read(size)

        def read(record, case_id, **kwargs):
            if record.pk == self.target.pk:
                return TargetStream(CHANGED if changed else RECEIPT)
            return open_private_file(record, case_id, **kwargs)

        def swap(*args):
            nonlocal changed
            parsed = run_parser(*args)
            changed = True
            return parsed

        with (
            patch("core.storage.open_private_file", side_effect=read),
            patch("document.analysis.attachments.run_parser", side_effect=swap),
        ):
            self.assertEqual(process_run(interrupted.pk), "source_changed")
            self.assertFalse(AnalysisResult.objects.filter(run=interrupted).exists())
            self.assertEqual(
                retry_analysis(self.users["owner"], self.case.pk, saved.pk)[2],
                "source_changed",
            )
            self.assertContains(self.client.get(detail), "Result withheld")
            self.assertEqual(self.client.get(export).status_code, 404)
        self.assertTrue(sizes)
        self.assertTrue(all(0 < size <= 64 * 1024 for size in sizes), sizes)

    def test_archiving_deletion_and_loss_of_view_access(self):
        saved = self.start(self.target, self.email)
        process_run(saved.pk)
        detail, export = self.urls(saved)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for role in ("viewer", "outsider"):
            self.login(role)
            for url in (
                detail,
                export,
                self.url("detail", self.email, "document") + "?email_part=2",
            ):
                self.assertEqual(self.client.get(url).status_code, 404)
        pending = self.start(self.target, self.email)
        self.login("owner")
        actor = self.users["owner"]
        set_evidence_archive(
            actor, self.case.pk, "document", self.email.pk, archived=True
        )
        self.assertEqual(process_run(pending.pk), "source_archived")
        self.assertContains(self.client.get(detail), "Result withheld")
        self.assertEqual(self.client.get(export).status_code, 404)
        self.assertEqual(
            retry_analysis(actor, self.case.pk, saved.pk)[2], "source_archived"
        )
        actor.is_superuser = True
        actor.save(update_fields=["is_superuser"])
        plan = plan_deletion(self.email, "document")
        self.assertFalse(plan.blocker)
        execute_deletion(plan, actor)
        self.assertFalse(AnalysisResult.objects.filter(run=saved).exists())
        self.assertTrue(DocumentEvidence.objects.filter(pk=self.target.pk).exists())
        self.assertEqual(self.client.get(export).status_code, 404)
