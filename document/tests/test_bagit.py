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

from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.analysis.retries import retry_analysis
from core.analysis.services import cancel_run, start_run
from core.analysis.worker import process_run
from core.case_search.material import rows
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult, AnalysisRun
from core.parsers import run_parser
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

    def test_storage_change_and_archive_withhold_receipts(self):
        saved = self.start(self.original)
        process_run(saved.pk)
        interrupted = self.start(self.original)
        self.login("viewer")
        detail, export = self.urls(saved)

        from core.storage import open_private_file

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
