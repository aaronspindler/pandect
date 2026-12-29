"""Generated originals and supplier CSVs. No live or bundled DROID profiles."""

import csv
import json
from hashlib import sha256, sha512
from io import BytesIO, StringIO
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from cases.transfer_archive import TransferError
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_records import GraphError, graph_file_id
from cases.transfer_validation import validate_files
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
from document.droid_parser import MAX_REPORT
from document.models import DocumentEvidence
from image.models import ImageEvidence

# Deliberately synthetic identifiers. The worker has no format registry.
TIFF = ("example/1", "image/tiff", "Tagged Image File Format", "6.0")
JPEG = ("example/2", "image/jpeg", "JPEG", "1.01")
ZIP = ("example/3", "application/zip", "Zip archive", "")
DOC = ("example/4", "", "Office document", "2007")


def picture(kind, color="red"):
    stream = BytesIO()
    Image.new("RGB", (24, 32), color).save(stream, format=kind)
    return stream.getvalue()


def claim(
    number,
    raw,
    *formats,
    name="scan.jpg",
    method="Signature",
    status="Done",
    mismatch=False,
    kind="File",
    digest=None,
):
    return [
        number,
        "",
        "https://example.invalid/do-not-follow",
        "/do/not/open",
        name,
        method,
        status,
        len(raw),
        kind,
        name.rsplit(".", 1)[-1],
        "2020-01-02",
        str(mismatch).lower(),
        sha256(raw).hexdigest() if digest is None else digest,
        len(formats),
        *(field for fmt in formats for field in fmt),
    ]


def report(*entries, column="SHA256_HASH", version=None):
    csv_file = StringIO(newline="")
    writer = csv.writer(csv_file, quoting=csv.QUOTE_ALL)
    slots = max([1, *(entry[13] for entry in entries)])
    columns = [
        "ID",
        "PARENT_ID",
        "URI",
        "FILE_PATH",
        "NAME",
        "METHOD",
        "STATUS",
        "SIZE",
        "TYPE",
        "EXT",
        "LAST_MODIFIED",
        "EXTENSION_MISMATCH",
        column,
        "FORMAT_COUNT",
    ]
    for slot in range(slots):
        columns.extend(
            f"{key}{slot or ''}"
            for key in ("PUID", "MIME_TYPE", "FORMAT_NAME", "FORMAT_VERSION")
        )
    writer.writerow(columns + ([] if version is None else ["SIGNATURE_VERSION"]))
    for entry in entries:
        row = entry + [""] * (len(columns) - len(entry))
        writer.writerow(row if version is None else row + [version])
    return csv_file.getvalue().encode("utf-8-sig")


class DroidReaderTests(SimpleTestCase):
    def test_default_export_and_zero_candidate_layout(self):
        raw = report(claim(1, b"", name='quoted, "scan".jpg', method=""))
        for data in (raw, raw.removesuffix(b',""' * 4 + b"\r\n")):
            result = run_parser("droid_report", data)
            row = result["rows"][0]
            self.assertEqual(row["name"], 'quoted, "scan".jpg')
            self.assertEqual(row["line"], 2)
            self.assertEqual(row["formats"], [])
            self.assertNotIn("do-not-follow", str(row))
            self.assertNotIn("/do/not/open", str(row))

    def test_bounded_schema_and_malformed_rows(self):
        entry = claim(1, b"x", TIFF)
        raw = report(entry)
        for invalid in (
            b"",
            b"\xff",
            b"A,B,C\n",
            raw[:-4],
            raw + b'"broken',
            raw.replace(b'"URI"', b'"ID"'),
            raw.replace(b"PUID", b"PUID1"),
            report(claim(1, b"", name="one\ntwo")),
            report(claim(1, b"", name="x" * 161)),
            report(claim(1, b"", name="x\u202ey")),
            report(claim(1, b"", *(TIFF,) * 5)),
            report(*([entry] * 129)),
            b"x" * (MAX_REPORT + 1),
        ):
            with self.subTest(size=len(invalid)), self.assertRaises(AnalysisError):
                run_parser("droid_report", invalid)
        largest = report(*[claim(i, b"file", TIFF, JPEG, ZIP, DOC) for i in range(128)])
        self.assertEqual(len(run_parser("droid_report", largest)["rows"]), 128)

    def test_image_check_has_no_reencoded_copy_or_metadata(self):
        for kind in ("JPEG", "PNG"):
            result = run_parser(
                "image_preview", picture(kind), options={"check_only": True}
            )
            self.assertEqual(result["format"], kind)
            self.assertNotIn("image", result)
            self.assertNotIn("raw", result)


@override_settings(PANDECT_AIRGAP=True)
class FormatComparisonTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.tiff = picture("TIFF")
        self.scan = self.original(self.tiff)
        self.row = claim(1, self.tiff, TIFF, mismatch=True)
        self.csv = self.document(report(self.row))

    def original(self, data, name="scan.jpg", case=None, model=ImageEvidence):
        case = case or self.case
        return model.objects.create(
            case=case,
            uploaded_by=case.owner,
            title=name,
            file=ContentFile(data, name=name),
        )

    def document(self, data, name="export.csv", case=None):
        return self.original(data, name, case, DocumentEvidence)

    def start(self, *files, role="editor", token=None):
        return start_run(
            self.users[role],
            self.case.pk,
            "droid_report",
            [
                {
                    "kind": "image" if isinstance(f, ImageEvidence) else "document",
                    "id": str(f.pk),
                }
                for f in files
            ],
            submission_id=token,
        )[0]

    def compare(self, *files):
        run = self.start(*files)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        return run.result.data

    def url_for(self, run, name):
        return reverse(f"core:analysis:{name}", args=[self.case.pk, run.pk])

    def test_preview_gap_with_duplicate_names_and_multiple_container_candidates(self):
        jpeg = picture("JPEG")
        truncated = jpeg[:30]
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("nested/do-not-read.txt", b"Not part of this comparison")
        zipped = stream.getvalue()
        originals = [
            self.scan,
            self.original(jpeg),
            self.original(truncated, "cut.jpg"),
            self.document(zipped, "pack.zip"),
        ]
        supplier = self.document(
            report(
                claim(2, jpeg, JPEG),
                self.row,
                claim(3, truncated, JPEG, name="cut.jpg"),
                claim(
                    4,
                    zipped,
                    ZIP,
                    DOC,
                    name="pack.zip",
                    method="Container",
                    kind="Container",
                ),
            )
        )
        with (
            patch("core.analysis.gateway.GatewayClient.request") as provider,
            patch("core.case_search.indexing.changed") as index,
            patch("socket.create_connection") as network,
        ):
            data = self.compare(supplier, *originals)
        provider.assert_not_called()
        index.assert_not_called()
        network.assert_not_called()
        self.assertEqual(data["outcome"], "partial")
        self.assertEqual(data["metrics"]["Failed preview checks"], 3)
        self.assertEqual(data["metrics"]["Possible format explanations"], 1)
        self.assertEqual(data["metrics"]["Report SHA-256"], supplier.sha256)
        tiff, good, broken, container = data["items"]
        self.assertEqual(tiff["label"], "No preview for reported format")
        self.assertEqual(tiff["values"]["Reported extension"], "jpg")
        self.assertIn("mismatch", tiff["values"]["Reason"])
        self.assertEqual(tiff["values"]["Signature set version"], "Unknown")
        self.assertEqual(tiff["values"]["Original SHA-256"], self.scan.sha256)
        self.assertEqual(tiff["anchors"][1]["line"], 3)
        self.assertEqual(good["anchors"][1]["line"], 2)
        self.assertNotEqual(good["source_ids"][0], tiff["source_ids"][0])
        self.assertEqual(good["label"], "Reported identification")
        self.assertEqual(good["values"]["Pandect check"], "JPEG")
        self.assertEqual(broken["label"], "Preview unresolved")
        self.assertEqual(
            broken["values"]["Pandect check"], "Could not decode the original"
        )
        self.assertEqual(container["label"], "Conflicting candidates")
        self.assertEqual(
            [c["PUID"] for c in container["values"]["Candidates"]], [ZIP[0], DOC[0]]
        )
        for text in ("do-not-follow", "/do/not/open", "nested/do-not-read"):
            self.assertNotIn(text, str(data))
        self.assertEqual(ImageEvidence.objects.count(), 3)
        self.assertEqual(DocumentEvidence.objects.count(), 3)
        for record in [supplier, *originals]:
            record.refresh_from_db()
            with open_private_file(record, self.case.pk) as content:
                self.assertEqual(sha256(content.read()).hexdigest(), record.sha256)
        self.assertEqual(self.scan.original_filename, "scan.jpg")

    def test_conflict_extension_guess_unknown_partial_and_unscanned(self):
        raw = [picture("JPEG", color) for color in ("red", "green", "blue", "black")]
        files = [self.original(data) for data in raw]
        supplier = self.document(
            report(
                claim(1, raw[0], TIFF),
                claim(2, raw[1], JPEG, method="Extension"),
                claim(3, raw[2], method=""),
                claim(4, raw[3], JPEG, status="Error"),
            )
        )
        data = self.compare(*files, supplier, self.scan)
        self.assertEqual(
            [i["label"] for i in data["items"]],
            [
                "Conflicting results",
                "Extension only",
                "Unknown format",
                "Incomplete scan",
                "No verified row",
            ],
        )
        self.assertEqual(data["metrics"]["Originals without a verified row"], 1)
        self.assertEqual(data["metrics"]["Possible format explanations"], 0)
        self.assertEqual(
            self.compare(self.document(report()), self.scan)["outcome"], "partial"
        )

    def test_utf8_disagrees_with_binary_signatures_but_allows_text_formats(self):
        note, second, xml = b"plain note", b"another note", b"<data />"
        data = self.compare(
            self.document(
                report(
                    claim(1, note, JPEG),
                    claim(2, second, ("example/5", "image/png", "PNG", "")),
                    claim(3, xml, ("example/6", "application/xml", "XML", "1.0")),
                )
            ),
            self.document(note, "note.txt"),
            self.document(second, "other.txt"),
            self.document(xml, "data.xml"),
        )
        self.assertEqual(
            [item["label"] for item in data["items"]],
            ["Conflicting results", "Conflicting results", "Reported identification"],
        )
        self.assertEqual(data["outcome"], "partial")
        self.assertEqual(data["metrics"]["Failed preview checks"], 0)

    def test_inconsistent_headers_and_incomplete_candidates_never_explain_failure(self):
        other = picture("TIFF", "green")
        message = b"Subject: Archive\n\nBody"
        supplier = self.document(
            report(
                claim(1, self.tiff, JPEG),
                claim(2, other, (" ", "image/tiff", "TIFF", "")),
                claim(3, message, DOC),
            )
        )
        data = self.compare(
            supplier,
            self.scan,
            self.original(other),
            self.document(message, "item.eml"),
        )
        conflict, incomplete, skipped = data["items"]
        self.assertEqual(conflict["label"], "Conflicting results")
        self.assertEqual(incomplete["label"], "Incomplete scan")
        self.assertEqual(skipped["label"], "Preview unchecked")
        self.assertEqual(data["metrics"]["Failed preview checks"], 2)
        self.assertEqual(data["metrics"]["Possible format explanations"], 0)

    def test_ambiguous_and_unbound_rows_never_link_an_original(self):
        wrong_size = self.row.copy()
        wrong_size[7] += 1
        duplicate = claim(2, self.tiff, JPEG)
        for data in (
            report(claim(1, self.tiff, TIFF, digest="")),
            report(claim(1, self.tiff, TIFF, digest="?" * 64)),
            report(claim("", self.tiff, TIFF)),
            report(wrong_size),
            report(self.row, self.row),
            report(self.row, duplicate),
            report(self.row, claim(1, b"other", JPEG)),
            report(self.row, column="HASH"),
            report(self.row, column="MD5_HASH"),
            report(self.row, column="SHA1_HASH"),
            report(claim(1, self.tiff, TIFF, kind="Folder")),
        ):
            result = self.compare(self.scan, self.document(data))
            first, *others = result["items"]
            self.assertEqual(first["label"], "No verified row")
            self.assertEqual(len(others), result["metrics"]["Supplied rows"])
            for row in others:
                expected = "Ambiguous row" if len(others) > 1 else "Unbound row"
                self.assertEqual(row["label"], expected)
                self.assertTrue(row["values"]["Reason"])
                self.assertTrue(set(first["source_ids"]).isdisjoint(row["source_ids"]))
        result = self.compare(
            self.scan, self.original(self.tiff, "other.jpg"), self.csv
        )
        self.assertEqual(result["metrics"]["Originals without a verified row"], 2)
        self.assertEqual(result["metrics"]["Ambiguous rows"], 1)

    def test_exact_sha512_retains_inert_claims_and_replays_one_submission(self):
        name = '<img src="https://example.invalid/pixel">'
        digest = sha512(self.tiff).hexdigest().upper()
        supplier = self.document(
            report(
                claim(1, self.tiff, TIFF, name=name, digest=digest),
                column="SHA512_HASH",
                version="supplier-test-set",
            )
        )
        token = uuid4()
        run = self.start(self.scan, supplier, token=token)
        self.assertEqual(self.start(self.scan, supplier, token=token), run)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        self.assertEqual(process_run(run.pk), "complete")
        self.assertFalse(run.external_processing)
        result = run.result
        self.assertEqual(result.provenance["source_inputs"], run.inputs)
        self.assertFalse(result.passages.exists() or result.findings.exists())
        self.assertFalse(rows(self.case, "report", "").filter(pk=result.pk).exists())
        self.assertEqual(
            result.data["items"][0]["source_ids"], [r["id"] for r in run.inputs]
        )
        self.login("viewer")
        page = self.client.get(self.url_for(run, "detail"))
        self.assertContains(page, "&lt;img src=")
        self.assertNotContains(page, name)
        self.assertContains(
            page, self.url("detail", self.scan, "image") + "?source_return="
        )
        self.assertContains(
            page, self.url("detail", supplier, "document") + "?source_return="
        )
        exported = json.loads(self.client.get(self.url_for(run, "download")).content)
        values = exported["result"]["items"][0]["values"]
        self.assertEqual(values["Reported checksum"], digest)
        self.assertEqual(values["Signature set version"], "supplier-test-set")
        self.assertIn("differs", values["Reason"])
        self.assertEqual(AnalysisResult.objects.count(), 1)

    def test_oversized_batch_is_rejected_before_any_storage_lookups(self):
        originals = [self.original(b"x") for _ in range(9)]
        with patch("core.analysis.source_resolution.original_exists") as exists:
            with self.assertRaisesMessage(ValidationError, "1–8"):
                self.start(self.csv, *originals)
            exists.assert_not_called()

    def test_no_cross_case_matching_or_search_and_selection_bounds(self):
        for role in ("viewer", "outsider"):
            with self.assertRaises((PermissionDenied, Http404)):
                self.start(self.csv, self.scan, role=role)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        outside = picture("PNG")
        other = self.original(outside, "outside.png", case=self.other_case)
        foreign = self.document(report(self.row), case=self.other_case)
        with self.assertRaises(Http404):
            self.start(self.csv, other)
        with self.assertRaises(Http404):
            self.start(foreign, self.scan)
        result = self.compare(self.scan, self.document(report(claim(1, outside, TIFF))))
        self.assertEqual(result["metrics"]["Unbound rows"], 1)
        self.assertNotIn(str(other.pk), str(result))
        self.assertNotIn("outside.png", str(result))
        for files in (
            (self.csv,),
            (self.scan,),
            (self.csv, self.document(report()), self.scan),
            (self.scan, self.document(b"x" * (MAX_REPORT + 1))),
        ):
            with self.assertRaises(ValidationError):
                self.start(*files)
        with (
            self.settings(PANDECT_ANALYSIS_MAX_BYTES=len(self.tiff)),
            self.assertRaises(ValidationError),
        ):
            self.start(self.csv, self.scan)
        self.login("editor")
        with (
            self.settings(PANDECT_AIRGAP=False),
            patch("core.analysis.submission_views.related_sources") as hosted,
        ):
            page = self.client.post(
                reverse("core:analysis:create", args=[self.case.pk]),
                {
                    "operation": "droid_report",
                    "browse_sources": "search",
                    "q": "export",
                },
            )
        hosted.assert_not_called()
        self.assertContains(page, "DROID report")
        self.assertNotContains(page, "outside.png")

    def test_failed_checks_recover_without_duplicate_publication(self):
        malformed = self.start(self.document(b"bad"), self.scan)
        with patch("socket.create_connection") as network:
            self.assertEqual(process_run(malformed.pk), "unsupported_droid_report")
        network.assert_not_called()
        cancelled = self.start(self.csv, self.scan)
        cancel_run(self.users["editor"], self.case.pk, cancelled.pk)
        self.assertEqual(process_run(cancelled.pk), "cancelled")
        interrupted = self.start(self.csv, self.scan)
        with patch(
            "document.analysis.droid.run_parser",
            side_effect=AnalysisError("parser_timeout"),
        ):
            self.assertEqual(process_run(interrupted.pk), "parser_timeout")
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, interrupted.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(retry.inputs, interrupted.inputs)
        with patch(
            "core.analysis.catalogue.project_result",
            side_effect=AnalysisError("processing_failed"),
        ) as publish:
            self.assertEqual(process_run(retry.pk), "processing_failed")
            publish.assert_called_once()
        self.assertFalse(AnalysisResult.objects.exists())
        final, created, error = retry_analysis(
            self.users["owner"], self.case.pk, retry.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(process_run(final.pk), str(final.result.pk))
        self.assertEqual(process_run(final.pk), "complete")
        self.assertEqual(AnalysisResult.objects.count(), 1)

    def test_revoked_at_publication_and_retry(self):
        saved = self.start(self.csv, self.scan)
        process_run(saved.pk)
        queued = self.start(self.csv, self.scan)
        current = self.start(self.csv, self.scan)

        def revoke(data, sources, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return data

        with patch(
            "core.analysis.worker.validate_output", side_effect=revoke
        ) as validated:
            self.assertEqual(process_run(current.pk), "access_removed")
            validated.assert_called_once()
        self.assertEqual(process_run(queued.pk), "access_removed")
        self.assertEqual(AnalysisResult.objects.count(), 1)
        with self.assertRaises((Http404, PermissionDenied)):
            retry_analysis(self.users["editor"], self.case.pk, saved.pk)
        self.login("editor")
        for page in ("detail", "download"):
            self.assertEqual(
                self.client.get(self.url_for(saved, page)).status_code, 404
            )

    def test_review_and_download_recheck_access_after_success_and_failure(self):
        saved = self.start(self.csv, self.scan)
        process_run(saved.pk)
        self.login("viewer")
        viewer = self.users["viewer"]
        reader = self.url("detail", self.csv, "document")
        image = self.url("preview", self.scan, "image")

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(case=self.case, user=viewer).delete()
            if fail:
                raise OSError
            return open_private_file(*args, **kwargs)

        for url in (
            self.url_for(saved, "detail"),
            self.url_for(saved, "download"),
            reader,
            image,
        ):
            for fail in (False, True):
                with (
                    self.subTest(url=url, fail=fail),
                    patch("core.storage.open_private_file", side_effect=revoke),
                ):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn(b"export.csv", response.content)
                CaseMembership.objects.create(
                    case=self.case, user=viewer, role="viewer"
                )

    def test_disabling_the_editor_during_final_verification_blocks_publication(self):
        run = self.start(self.csv, self.scan)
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
        saved = self.start(self.csv, self.scan)
        process_run(saved.pk)
        self.login("owner")
        actor = self.users["editor"]

        def archive(record, case_id, **kwargs):
            if record.pk == self.scan.pk:
                set_evidence_archive(
                    self.case.owner, case_id, "image", record.pk, archived=True
                )
            return open_private_file(record, case_id, **kwargs)

        for url in (self.url_for(saved, "detail"), self.url_for(saved, "download")):
            with (
                self.subTest(url=url),
                patch("core.storage.open_private_file", side_effect=archive),
            ):
                self.assertNotIn(
                    b"No preview for reported format", self.client.get(url).content
                )
            set_evidence_archive(
                self.case.owner, self.case.pk, "image", self.scan.pk, archived=False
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
        saved = self.start(self.csv, self.scan)
        process_run(saved.pk)
        self.login("owner")
        detail, download = (
            self.url_for(saved, "detail"),
            self.url_for(saved, "download"),
        )
        with (
            patch("core.analysis.source_resolution.original_exists") as exists,
            patch("core.storage.open_private_file", wraps=open_private_file) as opened,
        ):
            with patch("document.analysis.droid.reserve_request", return_value=False):
                for url in (detail, download):
                    response = self.client.get(url)
                    self.assertContains(
                        response, "Try again in a minute", status_code=429
                    )
                    self.assertEqual(response["Retry-After"], "60")
                    self.assertNotIn(b"export.csv", response.content)
                self.assertEqual(
                    retry_analysis(self.case.owner, self.case.pk, saved.pk)[2],
                    "original_review_rate_limit",
                )
            with patch(
                "document.analysis.droid.preview_slot",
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
        saved = self.start(self.csv, self.scan)
        process_run(saved.pk)

        def archive(*args, **kwargs):
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", self.csv.pk, archived=True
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
        saved = self.start(self.csv, self.scan)
        changed = self.start(self.csv, self.scan)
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
        with patch("core.storage.open_private_file", return_value=BytesIO(b"changed")):
            self.assertEqual(process_run(retry.pk), "source_changed")
        self.assertFalse(AnalysisResult.objects.exists())

    def open_file(self, key):
        for kind, item in (
            ("document.documentevidence", self.csv),
            ("image.imageevidence", self.scan),
        ):
            if graph_file_id(kind, item.pk) == key:
                return item.file.open("rb")
        self.fail("Unknown original")

    def test_import_checks_the_row_claim_and_its_exact_original(self):
        run = self.start(self.csv, self.scan)
        process_run(run.pk)
        graph, _ = capture(self.case)
        validate_files(graph, self.open_file)
        (result,) = graph["records"]["core.analysisresult"]
        (entry,) = result["data"]["items"]
        for row, key, replacement in (
            (entry, "label", "Reported identification"),
            (entry["anchors"][1], "line", 44),
            (entry["values"], "Pandect check", "JPEG"),
            (entry["values"]["Candidates"][0], "PUID", "example/4"),
            (result["provenance"], "method_version", "2"),
        ):
            previous = row[key]
            row[key] = replacement
            with self.subTest(field=key), self.assertRaises(GraphError):
                validate_files(graph, self.open_file)
            row[key] = previous

    def test_replay_is_bounded_deduplicated_and_handles_archived_history(self):
        source = self.scan
        for _ in range(2):
            run = self.start(self.csv, source)
            self.assertEqual(process_run(run.pk), str(run.result.pk))
        set_evidence_archive(
            self.case.owner, self.case.pk, "image", source.pk, archived=True
        )
        graph, _ = capture(self.case)
        with patch("document.analysis.droid.run_parser", wraps=run_parser) as reader:
            validate_files(graph, self.open_file)
            self.assertEqual(
                [call.args[0] for call in reader.call_args_list],
                ["droid_report", "image_preview"],
            )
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

    def test_original_or_report_replaced_and_archived(self):
        saved = self.start(self.csv, self.scan)
        process_run(saved.pk)
        self.login("viewer")
        detail = self.url_for(saved, "detail")
        export = self.url_for(saved, "download")

        def replace_after_check(data, sources, **kwargs):
            nonlocal changed
            changed = True
            return data

        def read(record, case_id, **kwargs):
            if changed and record.pk == replaced:
                return BytesIO(b"x" * record.byte_size)
            return open_private_file(record, case_id, **kwargs)

        for item in (self.csv, self.scan):
            replaced = item.pk
            current = self.start(self.csv, self.scan)
            changed = False
            with (
                patch("core.storage.open_private_file", side_effect=read),
                patch(
                    "core.analysis.worker.validate_output",
                    side_effect=replace_after_check,
                ),
            ):
                self.assertEqual(process_run(current.pk), "source_changed")
                self.assertFalse(AnalysisResult.objects.filter(run=current).exists())
                self.assertEqual(
                    retry_analysis(self.users["owner"], self.case.pk, saved.pk)[2],
                    "source_changed",
                )
                self.assertContains(self.client.get(detail), "Result withheld")
                self.assertEqual(self.client.get(export).status_code, 404)
        queued = self.start(self.csv, self.scan)
        set_evidence_archive(
            self.users["owner"], self.case.pk, "image", self.scan.pk, archived=True
        )
        self.assertEqual(process_run(queued.pk), "source_archived")
        self.assertContains(self.client.get(detail), "Result withheld")
        self.assertEqual(self.client.get(export).status_code, 404)
