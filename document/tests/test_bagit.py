"""Synthetic BagIt deliveries with independent payload and tag checksums."""

import json
from hashlib import sha256
from io import BytesIO
from stat import S_IFLNK
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from cases.transfer_archive import TransferError
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_records import GraphError, graph_file_id
from cases.transfer_validation import validate, validate_files
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.retries import retry_analysis, start_failed_retries
from core.analysis.services import cancel_run, start_run
from core.analysis.worker import process_run
from core.case_search.material import rows
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult, AnalysisRun
from core.parsers import run_parser
from core.storage import open_private_file
from core.tests.testing import EvidenceViewTestMixin
from document.bagit_parser import parse
from document.models import DocumentEvidence

PAYLOAD = "manifest-sha256.txt"
TAGS = "tagmanifest-sha256.txt"
INVOICE = "data/invoice.txt"


def manifest(files):
    return "".join(
        f"{sha256(data).hexdigest()}  {path.replace('%', '%25')}\r\n"
        for path, data in files.items()
    ).encode()


def delivery(version="1.0", payload=None):
    if payload is None:
        payload = {INVOICE: b"CAD 420\n", "data/read me.txt": b"Notes\n"}
    size = sum(map(len, payload.values()))
    tags = {
        "bagit.txt": (
            f"BagIt-Version: {version}\nTag-File-Character-Encoding: UTF-8\n"
        ).encode(),
        "bag-info.txt": (
            "Source-Organization: Fictional office\n"
            f"Payload-Oxum: {size}.{len(payload)}\n"
        ).encode(),
        PAYLOAD: manifest(payload),
    }
    return {**tags, TAGS: manifest(tags), **payload}


def package(files, root="", compression=ZIP_DEFLATED):
    stream = BytesIO()
    with ZipFile(stream, "w", compression) as archive:
        for path, data in files.items():
            archive.writestr(root + path if root else path, data)
    return stream.getvalue()


class ReceiptParserTests(SimpleTestCase):
    def read(self, files, **kwargs):
        return run_parser("bagit_receipt", package(files, **kwargs))

    def test_both_versions_and_five_fresh_faults(self):
        for version in ("0.97", "1.0"):
            for change, expected in (
                ("control", {}),
                ("missing", {INVOICE: "Missing"}),
                ("extra", {"data/extra.txt": "Unlisted"}),
                ("same size", {INVOICE: "Changed"}),
                ("rename", {INVOICE: "Missing", "data/voucher.txt": "Unlisted"}),
                ("tag", {"bag-info.txt": "Changed"}),
            ):
                with self.subTest(version=version, change=change):
                    files = delivery(version)
                    if change == "missing":
                        del files[INVOICE]
                    if change == "extra":
                        files["data/extra.txt"] = b"Extra"
                    if change == "same size":
                        files[INVOICE] = b"CAD 480\n"
                    if change == "rename":
                        files["data/voucher.txt"] = files.pop(INVOICE)
                    if change == "tag":
                        files["bag-info.txt"] += b"Note: changed\n"
                    receipt = self.read(files, root="Delivery/")
                    self.assertEqual(receipt["version"], version)
                    self.assertEqual(receipt["root"], "Delivery/")
                    self.assertEqual(
                        receipt["manifests"][PAYLOAD], files[PAYLOAD].decode()
                    )
                    self.assertEqual(receipt["manifests"][TAGS], files[TAGS].decode())
                    self.assertEqual(
                        {
                            r["path"]: r["status"]
                            for r in receipt["entries"]
                            if r["status"] != "Verified" and r["path"] != TAGS
                        },
                        expected,
                    )
                    self.assertEqual(
                        bool(receipt["warnings"]), change in {"missing", "extra"}
                    )

    def test_stored_bytes_percent_paths_and_uncovered_metadata(self):
        files = delivery(payload={"data/75% é.txt": b""})
        del files[TAGS]
        receipt = self.read(files, compression=0)
        rows = {r["path"]: r for r in receipt["entries"]}
        self.assertEqual(rows["bag-info.txt"]["status"], "Unchecked")
        row = rows["data/75% é.txt"]
        self.assertEqual(row["status"], "Verified")
        self.assertEqual(row["line"], 1)
        self.assertEqual(row["bytes"], 0)
        self.assertEqual(row["actual"], sha256(b"").hexdigest())

    def test_no_fetch_even_when_payload_is_missing(self):
        files = delivery()
        del files[INVOICE]
        files["fetch.txt"] = b"https://invalid.test/example 8 data/invoice.txt\n"
        receipt = self.read(files)
        # The isolated child has a separate interpreter. Exercise the same
        # function directly too, so a socket guard observes every attempt.
        with patch("socket.socket", side_effect=AssertionError) as connection:
            self.assertEqual(parse("bagit_receipt", package(files), {}), receipt)
        connection.assert_not_called()
        self.assertIn("fetch.txt", str(receipt["warnings"]))
        self.assertNotIn("invalid.test", str(receipt))

    def test_unsafe_ambiguous_or_unsupported_names_are_rejected(self):
        link = ZipInfo("data/link")
        link.external_attr = (S_IFLNK | 0o777) << 16
        for path in (
            "../escape",
            "/abs",
            "data//name",
            "C:/escape",
            "data/./dot",
            "data\\escape",
            "data/\u202eunsafe",
            "data/invoice.txt/child",
            "data/Invoice.txt",
            "Data/other",
            "data/é",
            "data/CON",
            link,
        ):
            with self.subTest(path=path), self.assertRaises(AnalysisError):
                self.read({**delivery(), "data/e\u0301": b"a", path: b"b"})

    def test_bad_manifests_and_declarations_do_not_imply_a_match(self):
        files = delivery()
        for name, value in (
            (PAYLOAD, files[PAYLOAD] * 2),
            (PAYLOAD, files[PAYLOAD].replace(b"data/", b"../")),
            (PAYLOAD, files[PAYLOAD].replace(b"invoice", b"INVOICE")),
            (PAYLOAD, files[PAYLOAD].replace(b"invoice", b"%2F")),
            (PAYLOAD, b"abc  data/read me.txt\n"),
            (PAYLOAD, b"\xff"),
            (TAGS, manifest({TAGS: b"x"})),
            (TAGS, manifest({INVOICE: b"x"})),
            (TAGS, manifest({"bagit.txt": b"x"})),
            ("bagit.txt", b"\xef\xbb\xbf" + files["bagit.txt"]),
            ("bagit.txt", files["bagit.txt"].replace(b"1.0", b"2.0")),
            ("manifest-md5.txt", b""),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(AnalysisError):
                self.read({**files, name: value})

    def test_directories_duplicates_and_unchecked_data(self):
        files = delivery(payload={"data/sub/a.txt": b"ok"})
        files["data/"] = files["data/sub/"] = b""
        self.assertEqual(self.read(files)["warnings"], [])
        repeated = BytesIO(package(files))
        with ZipFile(repeated, "a") as archive, self.assertWarns(UserWarning):
            archive.writestr("data/sub/a.txt", b"second member")
        with self.assertRaises(AnalysisError):
            run_parser("bagit_receipt", repeated.getvalue())
        for path in ("data/sub", "data/" + "a" * 236):
            with self.subTest(path=path), self.assertRaises(AnalysisError):
                self.read({**files, path: b"bad"})

    def test_empty_list_and_unsupported_zip_attributes(self):
        receipt = self.read(delivery(payload={}) | {"data/": b""})
        self.assertIn("no payload files", str(receipt["warnings"]))
        for flag, kind in ((0x400, "reparse"), (0x10, "directory")):
            member = ZipInfo(f"data/{kind}")
            member.external_attr = flag
            with self.assertRaises(AnalysisError):
                self.read(delivery() | {member: b"content"})
        alternate = ZipInfo("data/alternate")
        alternate.extra = b"up\x01\x00x"
        with self.assertRaises(AnalysisError):
            self.read(delivery() | {alternate: b"x"})

    def test_malformed_or_oversize_deliveries_never_get_a_receipt(self):
        valid = package(delivery(), compression=0)
        for raw in (
            valid[:-2],
            package(delivery() | {"data/nullfile": b""}).replace(
                b"data/nullfile", b"data/\x00ullfile"
            ),
            b"prefix" + valid,
            valid + b"suffix",
            valid.replace(b"CAD 420", b"CAD 480"),
            valid.replace(b"invoice.txt", b"receipt.txt", 1),
            package({**delivery(), **{f"data/{i}": b"" for i in range(251)}}),
            package({**delivery(), "data/large": bytes(16 * 1024 * 1024 + 1)}),
            package({**delivery(), PAYLOAD: bytes(128 * 1024 + 1)}),
            package(
                {
                    **delivery(),
                    "data/a": bytes(16 * 1024**2),
                    "data/b": bytes(16 * 1024**2),
                }
            ),
            package(
                {
                    **delivery(),
                    PAYLOAD: manifest({f"data/{i}": b"" for i in range(257)}),
                }
            ),
        ):
            with self.subTest(size=len(raw)), self.assertRaises(AnalysisError):
                run_parser("bagit_receipt", raw)


@override_settings(PANDECT_AIRGAP=True)
class SavedReceiptTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.files = delivery()
        self.raw = package(self.files, root="Delivery/")
        self.original = self.document(self.raw)

    def document(
        self, content, *, name="delivery.ZIP", source="First office", case=None
    ):
        case = case or self.case
        return DocumentEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title=name,
            source=source,
            file=ContentFile(content, name=name),
        )

    def start(self, *documents, role="editor", token=None):
        return start_run(
            self.users[role],
            self.case.pk,
            "bagit_receipt",
            [{"kind": "document", "id": str(d.pk)} for d in documents],
            submission_id=token,
        )[0]

    def urls(self, run):
        return [
            reverse(f"core:analysis:{name}", args=[self.case.pk, run.pk])
            for name in ("detail", "download")
        ]

    def test_identical_acquisitions_distinct_receipts_and_replay(self):
        second = self.document(self.raw, source="Second office")
        token = uuid4()
        first = self.start(self.original, token=token)
        self.assertEqual(self.start(self.original, token=token), first)
        other = self.start(second)
        with (
            patch("core.analysis.gateway.GatewayClient.request") as provider,
            patch("core.case_search.indexing.changed") as index,
        ):
            for run in (first, other):
                self.assertEqual(process_run(run.pk), str(run.result.pk))
                self.assertEqual(process_run(run.pk), "complete")
                self.assertFalse(run.external_processing)
                self.assertEqual(run.result.provenance["source_inputs"], run.inputs)
                self.assertFalse(run.result.passages.exists())
                self.assertFalse(run.result.findings.exists())
                self.assertFalse(
                    rows(self.case, "report", "").filter(pk=run.result.pk).exists()
                )
        provider.assert_not_called()
        index.assert_not_called()
        self.assertEqual(AnalysisRun.objects.count(), 2)
        self.assertEqual(DocumentEvidence.objects.count(), 2)
        a, b = (run.result.data["items"][0] for run in (first, other))
        self.assertNotEqual(a["source_ids"], b["source_ids"])
        self.assertEqual(a["values"]["Reported source"], "First office")
        self.assertEqual(b["values"]["Reported source"], "Second office")
        self.assertEqual(a["values"]["Delivery SHA-256"], self.original.sha256)
        self.assertEqual(a["values"]["Validator"], "Pandect BagIt receipt 1")
        self.assertEqual(a["values"]["Supported algorithm"], "SHA-256")
        self.assertEqual(a["values"]["BagIt version"], "1.0")
        self.assertEqual(first.result.data["metrics"]["Received payload bytes"], 14)
        self.assertEqual(first.result.data["metrics"]["Verified"], 5)
        self.assertEqual(first.result.data["metrics"]["Unchecked"], 1)
        row = next(r for r in first.result.data["items"] if r["text"] == INVOICE)
        self.assertEqual(
            row["anchors"],
            [
                {
                    "source_id": first.inputs[0]["id"],
                    "manifest": PAYLOAD,
                    "line": 1,
                    "member": "Delivery/" + INVOICE,
                }
            ],
        )
        self.assertEqual(row["values"]["Received bytes"], 8)
        self.assertEqual(
            row["values"]["Expected SHA-256"], sha256(self.files[INVOICE]).hexdigest()
        )
        self.login("viewer")
        detail, export = self.urls(first)
        page = self.client.get(detail)
        self.assertContains(page, "First office")
        self.assertContains(
            page, self.url("detail", self.original, "document") + "?source_return="
        )
        self.assertNotContains(page, "Second office")
        saved = self.client.get(export)
        self.assertEqual(
            json.loads(saved.content)["result"]["manifests"][PAYLOAD],
            self.files[PAYLOAD].decode(),
        )
        retry, created, error = retry_analysis(
            self.users["owner"], self.case.pk, first.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(retry.previous_run_id, first.pk)
        self.assertEqual(retry.inputs, first.inputs)
        process_run(retry.pk)
        self.assertEqual(retry.result.data, first.result.data)
        self.assertEqual(AnalysisResult.objects.count(), 3)
        self.assertEqual(self.client.get(export).content, saved.content)

    def test_missing_last_file_is_first_discrepancy(self):
        files = delivery(payload={f"data/{i}.txt": b"X" for i in range(124)})
        del files["data/123.txt"]
        files["data/100.txt"] = b"Y"
        run = self.start(self.document(package(files)))
        process_run(run.pk)
        self.assertEqual(process_run(run.pk), "partial")
        data = run.result.data
        self.assertIn(
            "The manifest lists 124 payload files. The delivery contains 123.",
            data["summary"],
        )
        self.assertEqual(data["metrics"]["Received payload bytes"], 123)
        missing, changed = data["items"][1:3]
        self.assertEqual(missing["label"], "Missing")
        self.assertEqual(missing["text"], "data/123.txt")
        self.assertEqual(missing["anchors"][0]["line"], 124)
        self.assertNotIn("member", missing["anchors"][0])
        self.assertNotIn("Received bytes", missing["values"])
        self.assertEqual(changed["label"], "Changed")
        self.assertNotEqual(
            changed["values"]["Expected SHA-256"], changed["values"]["Received SHA-256"]
        )
        self.login("viewer")
        page = self.client.get(self.urls(run)[0])
        self.assertContains(page, "data/123.txt")
        self.assertContains(page, "line 124")
        self.assertContains(page, "data/100.txt")

    def test_local_picker_and_current_case_permissions(self):
        for role in ("viewer", "outsider"):
            with self.assertRaises((PermissionDenied, Http404)):
                self.start(self.original, role=role)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        other = self.document(
            self.raw, name="delivery-outside.zip", case=self.other_case
        )
        with self.assertRaises(Http404):
            self.start(other)
        with self.assertRaises(ValidationError):
            self.start(self.original, self.document(self.raw))
        with self.assertRaises(ValidationError):
            self.start(self.document(self.raw, name="not-a-zip.txt"))
        with (
            self.settings(PANDECT_ANALYSIS_MAX_BYTES=len(self.raw) - 1),
            self.assertRaises(ValidationError),
        ):
            self.start(self.original)
        self.login("editor")
        with (
            self.settings(PANDECT_AIRGAP=False),
            patch("core.analysis.submission_views.related_sources") as hosted,
        ):
            page = self.client.post(
                reverse("core:analysis:create", args=[self.case.pk]),
                {
                    "operation": "bagit_receipt",
                    "browse_sources": "search",
                    "q": "delivery",
                },
            )
        hosted.assert_not_called()
        self.assertContains(page, "ZIP document")
        self.assertNotContains(page, "delivery-outside.zip")
        self.assertFalse(AnalysisRun.objects.exists())

    def test_bad_input_cancellation_timeout_and_retry(self):
        bad = self.start(self.document(b"not a ZIP"))
        self.assertEqual(process_run(bad.pk), "unsupported_bagit_delivery")
        cancelled = self.start(self.original)
        cancel_run(self.users["editor"], self.case.pk, cancelled.pk)
        self.assertEqual(process_run(cancelled.pk), "cancelled")
        run = self.start(self.original)
        with patch(
            "document.analysis.bagit.run_parser",
            side_effect=AnalysisError("parser_timeout"),
        ):
            self.assertEqual(process_run(run.pk), "parser_timeout")
        self.assertFalse(AnalysisResult.objects.exists())
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, run.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(process_run(retry.pk), str(retry.result.pk))
        self.assertEqual(AnalysisResult.objects.count(), 1)

    def test_interrupted_publication_rolls_back_only_the_new_receipt(self):
        saved = self.start(self.original)
        process_run(saved.pk)
        interrupted = self.start(self.original)

        def stop_after_insert(result):
            self.assertTrue(AnalysisResult.objects.filter(pk=result.pk).exists())
            raise AnalysisError("processing_failed")

        with patch(
            "core.analysis.catalogue.project_result", side_effect=stop_after_insert
        ) as publish:
            self.assertEqual(process_run(interrupted.pk), "processing_failed")
            publish.assert_called_once()
        self.assertEqual(AnalysisResult.objects.get().pk, saved.result.pk)
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, interrupted.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(process_run(retry.pk), str(retry.result.pk))
        self.assertEqual(retry.result.data, saved.result.data)
        self.assertEqual(AnalysisResult.objects.count(), 2)

    def test_removal_during_work_prevents_publication_and_review(self):
        saved = self.start(self.original)
        process_run(saved.pk)
        queued = self.start(self.original)
        running = self.start(self.original)

        def revoke(*args):
            parsed = run_parser(*args)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return parsed

        with patch("document.analysis.bagit.run_parser", side_effect=revoke) as parser:
            self.assertEqual(process_run(running.pk), "access_removed")
            self.assertEqual(process_run(queued.pk), "access_removed")
            parser.assert_called_once()
        self.assertEqual(AnalysisResult.objects.count(), 1)
        self.login("editor")
        for url in self.urls(saved):
            self.assertEqual(self.client.get(url).status_code, 404)

    def saved(self):
        run = self.start(self.original)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        return run

    def open_file(self, key):
        self.assertEqual(
            key, graph_file_id("document.documentevidence", self.original.pk)
        )
        return BytesIO(self.raw)

    def test_review_and_download_recheck_access_after_success_and_failure(self):
        saved = self.saved()
        self.login("viewer")
        viewer = self.users["viewer"]
        reader = self.url("detail", self.original, "document")

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(case=self.case, user=viewer).delete()
            if fail:
                raise OSError
            return open_private_file(*args, **kwargs)

        for url in (*self.urls(saved), reader):
            for fail in (False, True):
                with (
                    self.subTest(url=url, fail=fail),
                    patch("core.storage.open_private_file", side_effect=revoke),
                ):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn(b"First office", response.content)
                CaseMembership.objects.create(
                    case=self.case, user=viewer, role="viewer"
                )

    def test_disabling_the_editor_during_final_verification_blocks_publication(self):
        run = self.start(self.original)
        actor = self.users["editor"]
        reads = []

        def deactivate(record, case_id, **kwargs):
            reads.append((record.pk, kwargs.get("deadline")))
            if len(reads) == 2:
                actor.is_active = False
                actor.save(update_fields=["is_active"])
            return open_private_file(record, case_id, **kwargs)

        with patch("core.storage.open_private_file", side_effect=deactivate):
            self.assertEqual(process_run(run.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.exists())
        self.assertIsNotNone(reads[-1][1])
        self.assertEqual(len(reads), 2)

    def test_retry_and_report_recheck_active_sources_after_read(self):
        saved = self.saved()
        self.login("owner")
        actor = self.users["editor"]

        def archive(record, case_id, **kwargs):
            if record.pk == self.original.pk:
                set_evidence_archive(
                    self.case.owner, case_id, "document", record.pk, archived=True
                )
            return open_private_file(record, case_id, **kwargs)

        for url in self.urls(saved):
            with (
                self.subTest(url=url),
                patch("core.storage.open_private_file", side_effect=archive),
            ):
                self.assertNotIn(b"First office", self.client.get(url).content)
            set_evidence_archive(
                self.case.owner,
                self.case.pk,
                "document",
                self.original.pk,
                archived=False,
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
        saved = self.saved()
        self.login("owner")
        detail, download = self.urls(saved)
        with (
            patch("core.analysis.source_resolution.original_exists") as exists,
            patch("core.storage.open_private_file", wraps=open_private_file) as opened,
        ):
            with patch("document.analysis.bagit.reserve_request", return_value=False):
                for url in (detail, download):
                    response = self.client.get(url)
                    self.assertContains(
                        response, "Try again in a minute", status_code=429
                    )
                    self.assertEqual(response["Retry-After"], "60")
                    self.assertNotIn(b"First office", response.content)
                self.assertEqual(
                    retry_analysis(self.case.owner, self.case.pk, saved.pk)[2],
                    "original_review_rate_limit",
                )
            with patch(
                "document.analysis.bagit.preview_slot",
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
                (first,) = opened.call_args_list
                self.assertIsNotNone(first.kwargs["deadline"])
            opened.reset_mock()
            retry, created, error = retry_analysis(
                self.case.owner, self.case.pk, saved.pk
            )
            self.assertTrue(created, error)
            self.assertEqual(retry.inputs, saved.inputs)
            self.assertEqual(opened.call_count, len(saved.inputs))
            exists.assert_not_called()

    def test_archive_between_verification_and_retry_lock_prevents_dispatch(self):
        saved = self.saved()

        def archive(*args, **kwargs):
            set_evidence_archive(
                self.case.owner,
                self.case.pk,
                "document",
                self.original.pk,
                archived=True,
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

    def test_failed_page_checks_pins_without_storage_and_worker_checks_bytes(self):
        saved = self.start(self.original)
        changed = self.start(self.original)
        AnalysisRun.objects.filter(pk__in=[saved.pk, changed.pk]).update(
            status="failed", finished_at=timezone.now()
        )
        changed.inputs[0]["sha256"] = "0" * 64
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
        with patch("core.storage.open_private_file", return_value=BytesIO(b"changed")):
            self.assertEqual(process_run(retry.pk), "source_changed")
        self.assertFalse(AnalysisResult.objects.exists())

    def test_uuid_spelling_preserves_receipt_retry_and_transfer(self):
        expected = self.saved().inputs
        for spelling in (self.original.pk.hex, str(self.original.pk).upper()):
            with self.subTest(spelling=spelling):
                run, _ = start_run(
                    self.users["editor"],
                    self.case.pk,
                    "bagit_receipt",
                    [{"kind": "document", "id": spelling}],
                )
                self.assertEqual(process_run(run.pk), str(run.result.pk))
                graph, _ = capture(self.case)
                validate_files(graph, self.open_file)
                self.assertEqual(run.inputs, expected)
                retry, created, error = retry_analysis(
                    self.case.owner, self.case.pk, run.pk
                )
                self.assertTrue(created, error)
                self.assertEqual(retry.inputs, expected)
                self.assertEqual(process_run(retry.pk), str(retry.result.pk))

    def test_rejects_geocode_candidate_before_opening_delivery(self):
        choice = {
            "kind": "document",
            "id": str(self.original.pk),
            "geocode_candidate": 0,
        }
        with (
            patch("core.analysis.source_resolution.original_exists") as probe,
            self.assertRaises(ValidationError),
        ):
            start_run(self.users["editor"], self.case.pk, "bagit_receipt", [choice])
        probe.assert_not_called()
        self.assertFalse(AnalysisRun.objects.exists())

    def test_import_requires_one_original_snapshot_even_on_failed_receipts(self):
        failed = self.start(self.original)
        AnalysisRun.objects.filter(pk=failed.pk).update(
            status="failed", error_code="parser_timeout", finished_at=timezone.now()
        )
        graph, _ = capture(self.case)
        validate(graph)
        (run,) = graph["records"]["core.analysisrun"]
        (original,) = run["inputs"]
        for inputs in (
            [],
            [original | {"geocode_candidate": 0}],
            [original | {"id": str(uuid4())}],
            [original | {"sha256": "f" * 64}],
        ):
            run["inputs"] = inputs
            with self.subTest(inputs=inputs), self.assertRaises(GraphError):
                validate(graph)

        DocumentEvidence.objects.filter(pk=self.original.pk).delete()
        unavailable, _ = capture(self.case)
        validate(unavailable)
        validate_files(unavailable, lambda key: self.fail("Missing source"))

    def test_import_rejects_provider_claims_for_local_runs_even_without_results(self):
        self.saved()
        failed = self.start(self.original)
        AnalysisRun.objects.filter(pk=failed.pk).update(
            status="failed", error_code="parser_timeout", finished_at=timezone.now()
        )
        graph, _ = capture(self.case)
        validate(graph)
        execution = {"location": "external", "model": "Example"}
        for run in graph["records"]["core.analysisrun"]:
            for key, value in (
                ("parameters", {"_execution": execution}),
                ("external_processing", True),
            ):
                original = run[key]
                run[key] = value
                with (
                    self.subTest(status=run["status"], field=key),
                    self.assertRaises(GraphError),
                ):
                    validate(graph)
                run[key] = original
        (result,) = graph["records"]["core.analysisresult"]
        result["provenance"]["execution"] = execution
        with self.assertRaises(GraphError):
            validate_files(graph, self.open_file)

    def test_import_replays_manifest_status_and_member_against_the_retained_zip(self):
        self.saved()
        graph, _ = capture(self.case)
        validate_files(graph, self.open_file)
        (result,) = graph["records"]["core.analysisresult"]
        data = result["data"]
        entry = next(item for item in data["items"] if item.get("text") == INVOICE)
        for row, key, replacement in (
            (entry, "label", "Changed"),
            (entry["anchors"][0], "member", "Delivery/data/other"),
            (entry["anchors"][0], "line", 2),
            (data["manifests"], PAYLOAD, "changed"),
            (data["items"][0]["values"], "Reported source", "Other office"),
            (entry["values"], "Expected SHA-256", "a" * 64),
            (result["provenance"], "method_version", "2"),
        ):
            saved = row[key]
            row[key] = replacement
            with self.subTest(key=key), self.assertRaises(GraphError):
                validate_files(graph, self.open_file)
            row[key] = saved
        with self.assertRaises(GraphError):
            validate_files(graph, lambda key: BytesIO(self.raw[:-1] + b"X"))

    def test_import_preserves_the_reported_source_across_edits_and_repeated_runs(self):
        first = self.saved()
        self.saved()
        self.original.source = "Corrected office"
        self.original.save(update_fields=["source"])
        set_evidence_archive(
            self.case.owner, self.case.pk, "document", self.original.pk, archived=True
        )
        graph, _ = capture(self.case)
        with patch("document.analysis.bagit.run_parser", wraps=run_parser) as parser:
            validate_files(graph, self.open_file)
            parser.assert_called_once()
        self.assertEqual(first.result.provenance["reported_source"], "First office")
        with DiskRecords.open(16 * 1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate_files(large, self.open_file)
        for name in ("MAX_RECEIPT_FILES", "MAX_RECEIPT_BYTES", "RECEIPT_SECONDS"):
            with (
                self.subTest(name=name),
                patch("cases.transfer_validation." + name, 0),
                self.assertRaises(TransferError) as raised,
            ):
                validate_files(graph, self.open_file)
            self.assertEqual(raised.exception.code, "receipt_limit")
        graph["records"]["document.documentevidence"] = []
        validate_files(
            graph, lambda key: self.fail("A missing source stays unavailable")
        )

    def test_storage_change_and_archive_withhold_receipts(self):
        saved = self.start(self.original)
        process_run(saved.pk)
        interrupted = self.start(self.original)
        self.login("viewer")
        detail, export = self.urls(saved)

        changed = False

        def read(record, case_id, **kwargs):
            if changed:
                return BytesIO(self.raw[:-1] + b"X")
            return open_private_file(record, case_id, **kwargs)

        def swap(*args):
            nonlocal changed
            parsed = run_parser(*args)
            changed = True
            return parsed

        with (
            patch("core.storage.open_private_file", side_effect=read),
            patch("document.analysis.bagit.run_parser", side_effect=swap),
        ):
            self.assertEqual(process_run(interrupted.pk), "source_changed")
            self.assertFalse(AnalysisResult.objects.filter(run=interrupted).exists())
            self.assertEqual(
                retry_analysis(self.users["owner"], self.case.pk, saved.pk)[2],
                "source_changed",
            )
            self.assertContains(self.client.get(detail), "Result withheld")
            self.assertEqual(self.client.get(export).status_code, 404)
        queued = self.start(self.original)
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "document",
            self.original.pk,
            archived=True,
        )
        self.assertEqual(process_run(queued.pk), "source_archived")
        self.assertContains(self.client.get(detail), "Result withheld")
        self.assertEqual(self.client.get(export).status_code, 404)
