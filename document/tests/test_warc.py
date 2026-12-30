"""Synthetic captures. No collector, site, real account or private headers."""

import base64
import gzip
import hashlib
import json
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.tests.testing import file_source
from core.analysis.worker import process_run
from core.models import AnalysisRun, CaseAnalysisBatch
from core.parser_contract import MAX_BYTES, ParserFailure
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from document.analysis.deterministic import native_text
from document.models import DocumentEvidence
from document.web_archive import inspect_archive

BODY = b'<script>fetch("https://never.example.test/")</script>hidden-body'
PRIVATE = (
    "private-cookie",
    "other-item",
    "hidden-body",
    "private-query",
    "never.example.test",
)
CAPTURED = "2025-01-02T15:04:05Z"


def digest(content):
    return b"sha256:" + base64.b32encode(hashlib.sha256(content).digest()).rstrip(b"=")


def record(block, *, kind="response", number=1, extra=b"", date=CAPTURED):
    return (
        b"WARC/1.1\r\n"
        + f"WARC-Type: {kind}\r\n".encode()
        + b"WARC-Record-ID: <urn:uuid:00000000-0000-4000-8000-"
        + f"{number:012}>\r\n".encode()
        + f"WARC-Date: {date}\r\n".encode()
        + b"WARC-Target-URI: https://harbour.example.test/notice?private-query\r\n"
        + b"Content-Type: application/http; msgtype=response\r\n"
        + b"WARC-Block-Digest: "
        + digest(block)
        + b"\r\n"
        + extra
        + f"Content-Length: {len(block)}\r\n\r\n".encode()
        + block
        + b"\r\n\r\n"
    )


def response(body=BODY, *, status=200, headers=b"", **options):
    block = (
        f"HTTP/1.1 {status} Example\r\n".encode()
        + b"Date: Thu, 02 Jan 2025 15:04:02 GMT\r\n"
        + b"Last-Modified: Tue, 31 Dec 2024 21:00:00 GMT\r\n"
        + b"Set-Cookie: private-cookie\r\n"
        + b"Content-Type: text/html; charset=utf-8\r\n"
        + headers
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    extra = options.pop("extra", b"WARC-Payload-Digest: " + digest(body) + b"\r\n")
    return record(block, extra=extra, **options)


class WebArchiveParserTests(SimpleTestCase):
    def test_one_response_never_discloses_raw_headers_or_body(self):
        parsed = run_parser("document_preview", response())
        self.assertEqual(parsed["format"], "WARC")
        for value in PRIVATE:
            self.assertNotIn(value, json.dumps(parsed))
        item = parsed["record"]
        self.assertEqual(item["number"], 1)
        self.assertEqual(item["status"], 200)
        self.assertEqual(item["captured"], CAPTURED)
        self.assertEqual(item["block_digest"], "Verified · SHA-256")
        self.assertEqual(item["payload_digest"], "Verified · SHA-256")

    def test_native_text_never_indexes_an_archive_as_utf8_or_mail(self):
        for name in ["notice.warc", "renamed.txt", "renamed.eml"]:
            with self.subTest(name=name):
                parsed = native_text(
                    [file_source(response(), original_filename=name)], {}
                )
                self.assertEqual(parsed["outcome"], "unsupported")
                for value in PRIVATE:
                    self.assertNotIn(value, json.dumps(parsed))

    def test_gzip_members_and_duplicate_record_ids_keep_separate_positions(self):
        first = response(b"other-item", status=404)
        second = response()
        compressed = gzip.compress(first)
        content = compressed + gzip.compress(second)
        preview = run_parser(
            "document_preview", content, options={"archive": "WARC", "warc_record": 2}
        )
        self.assertEqual(preview["choices"], [1, 2])
        self.assertTrue(preview["duplicate_id"])
        row = preview["record"]
        self.assertEqual((row["member"], row["start"], row["end"]), (2, 0, len(second)))
        self.assertEqual(row["member_start"], len(compressed))
        self.assertEqual(row["member_end"], len(content))
        self.assertEqual(row["sha256"], hashlib.sha256(BODY).hexdigest())
        for value in PRIVATE:
            self.assertNotIn(value, json.dumps(preview))
        single = inspect_archive(gzip.compress(first + second), 2)["record"]
        self.assertEqual(
            (single["member"], single["start"], single["end"]),
            (1, len(first), len(first + second)),
        )

    def test_digests_are_independent_and_never_accept_unverified_partial_data(self):
        changed = response().replace(b"hidden-body", b"edited-body")
        self.assertEqual(
            inspect_archive(changed)["record"]["block_digest"], "Mismatch · SHA-256"
        )
        wrong = response(
            extra=b"WARC-Payload-Digest: " + digest(b"different") + b"\r\n"
        )
        report = inspect_archive(wrong)["record"]
        self.assertEqual(report["block_digest"], "Verified · SHA-256")
        self.assertEqual(report["payload_digest"], "Mismatch · SHA-256")
        for original, message in [
            (response(status=206), "Partial response"),
            (
                response(
                    extra=b"WARC-Truncated: time\r\nWARC-Payload-Digest: "
                    + digest(BODY)
                    + b"\r\n"
                ),
                "Partial response",
            ),
            (response(headers=b"Transfer-Encoding: chunked\r\n"), "Transfer encoding"),
            (
                response(status=206, headers=b"Transfer-Encoding: chunked\r\n"),
                "Partial response",
            ),
            (
                response().replace(
                    f"Length: {len(BODY)}\r\n".encode(),
                    f"Length: {len(BODY) + 1}\r\n".encode(),
                ),
                "Partial response",
            ),
            (
                record(
                    b"",
                    kind="revisit",
                    extra=b"WARC-Payload-Digest: " + digest(BODY) + b"\r\n",
                ),
                "Revisit",
            ),
            (record(b""), "Empty response"),
        ]:
            with self.subTest(message=message):
                report = inspect_archive(original)["record"]
                self.assertIn(message, report["gap"])
                self.assertIn(report["payload_digest"], ("Not supplied", "Not checked"))
                self.assertNotIn("sha256", report)

    def test_withhold_untrusted_target_header_and_identifier_values(self):
        source = (
            record(
                b"HTTP/1.1 200 private-cookie\r\nDate: private-query\r\n"
                b"X-Extra: other-item\r\nContent-Type: text/other-item\r\n"
                b"Set-Cookie: hidden-body\r\n\r\n"
            )
            .replace(
                b"harbour.example.test", b"other-item:hidden-body@never.example.test"
            )
            .replace(b"urn:uuid:", b"urn:other-item:")
        )
        result = inspect_archive(source)
        for value in PRIVATE:
            self.assertNotIn(value, json.dumps(result))
        self.assertFalse(result["record"]["site"])
        self.assertEqual(result["record"]["date"], "Unrecognized date")

    def test_reject_unsafe_members_incomplete_framing_and_expansion(self):
        first = response()
        compressed = gzip.compress(first)
        traversal = (
            compressed[:3]
            + b"\x08"
            + compressed[4:10]
            + b"../hidden.warc\x00"
            + compressed[10:]
        )
        for label, data in [
            ("empty archive", b""),
            ("hidden WARC gap", response(extra=b"X-Note: a\nWARC-Truncated: time\r\n")),
            (
                "hidden transfer encoding",
                response(headers=b"X-Note: a\rTransfer-Encoding: chunked\r\n"),
            ),
            (
                "wrong message type",
                first.replace(b"msgtype=response", b"msgtype=request"),
            ),
            ("unsafe member", traversal),
            ("corrupt CRC", compressed[:-5] + b"\x01" * 5),
            ("incomplete sibling", first + first[:-1]),
            (
                "ambiguous length",
                first.replace(
                    b"Content-Length:", b"Content-Length: 1\r\nContent-Length:", 1
                ),
            ),
            ("extra bytes", first + b"hidden-body"),
            ("bad date", response(date="yesterday")),
            ("header budget", response(headers=b"X-Long: " + b"a" * 32768 + b"\r\n")),
            ("record budget", first * 101),
            ("expansion budget", gzip.compress(b"_" * (MAX_BYTES + 1))),
        ]:
            with self.subTest(label=label), self.assertRaises(ParserFailure):
                inspect_archive(data, 1)
        with self.assertRaisesMessage(AnalysisError, "unsupported_wacz"):
            run_parser(
                "document_preview", b"PK\x03\x04../private", options={"archive": "WACZ"}
            )


class WebArchiveReaderTests(EvidenceViewTestMixin, TestCase):
    def upload(self, content, name="harbour.warc", **overrides):
        return DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Harbour notice",
            file=SimpleUploadedFile(name, content, content_type="application/warc"),
            **overrides,
        )

    def test_select_only_the_requested_response(self):
        self.login("viewer")
        first = response(b"other-item", status=404)
        item = self.upload(first + response(number=2))
        url = self.url("detail", item, kind="document")
        choose = self.client.get(url)
        self.assertContains(choose, "Choose a record")
        selected = self.client.get(url, {"warc_record": 2})
        self.assertContains(selected, "HTTP 200")
        for page in (choose, selected):
            for value in PRIVATE:
                self.assertNotContains(page, value)
        self.assertNotContains(selected, "HTTP 404")
        self.assertContains(selected, "Record 2")
        self.assertContains(selected, "Verified · SHA-256", count=2)

    def test_unsupported_selected_http_keeps_other_records_reachable(self):
        self.login("viewer")
        malformed = record(b"HTTP/1.1 200 OK\r\nBad header: private-cookie\r\n\r\n")
        item = self.upload(malformed + response(number=2))
        url = self.url("detail", item, kind="document")
        failed = self.client.get(url, {"warc_record": 1})
        self.assertContains(failed, "Cannot inspect record 1")
        self.assertContains(failed, "Open record")
        self.assertNotContains(failed, "HTTP 200")
        self.assertNotContains(failed, "private-cookie")
        self.assertContains(self.client.get(url, {"warc_record": 2}), "HTTP 200")

    def test_missing_and_ambiguous_selections_never_default_to_a_different_record(self):
        self.login("viewer")
        request = record(b"Authorization: private-cookie", kind="request")
        item = self.upload(request + response(number=2))
        url = self.url("detail", item, kind="document")
        self.assertContains(self.client.get(url), "Record 2")
        for selector in ("1", "0", "-1", "1000", "other-item", ["1", "2"]):
            with self.subTest(selector=selector):
                result = self.client.get(url, {"warc_record": selector})
                self.assertContains(result, "That record is unavailable")
                self.assertNotContains(result, "HTTP 200")
                self.assertNotContains(result, "private-cookie")
                self.assertNotIn("warc_record", dict(result.context["page_fields"]))
        empty = self.upload(request)
        self.assertContains(
            self.client.get(self.url("detail", empty, kind="document")),
            "no response or revisit",
        )
        unsupported = self.upload(b"PK\x03\x04other-item", "bundle.wacz")
        page = self.client.get(self.url("detail", unsupported, kind="document"))
        self.assertContains(page, "WACZ packages are unsupported")
        self.assertNotContains(page, "other-item")

    def test_repeat_intake_automatic_processing_and_export_keep_original_private(self):
        self.login("editor")
        content = response() + response(b"other-item", number=2)

        def submit():
            return self.client.post(
                self.url("create"),
                self.payload(
                    "document",
                    file=SimpleUploadedFile(
                        "notices.warc", content, content_type="application/warc"
                    ),
                ),
                HTTP_ACCEPT="application/json",
            )

        created = submit()
        self.assertEqual(created.status_code, 201)
        item = DocumentEvidence.objects.get(pk=created.json()["id"])
        self.assertEqual(item.sha256, hashlib.sha256(content).hexdigest())
        repeated = submit()
        self.assertEqual(repeated.status_code, 409)
        self.assertEqual(
            [obj["id"] for obj in repeated.json()["matches"]], [str(item.pk)]
        )
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        batch = CaseAnalysisBatch.objects.get(case=self.case)
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        run = batch.runs.get(operation="native_text")
        with patch("core.analysis.gateway.GatewayClient.request") as model:
            process_run(run.pk)
            process_run(run.pk)
        model.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "unsupported")
        self.assertFalse(run.external_processing)
        self.assertEqual(AnalysisRun.objects.count(), 1)
        self.assertFalse(run.result.passages.exists())
        self.login("viewer")
        url = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        exported = self.client.get(url)
        self.assertEqual(exported.status_code, 200)
        for phrase in PRIVATE:
            self.assertNotIn(phrase, json.dumps(run.result.data))
            self.assertNotContains(exported, phrase)
        self.assertContains(exported, item.sha256)
        download = self.client.get(self.url("download", item, kind="document"))
        self.assertEqual(b"".join(download.streaming_content), content)

    def test_warn_before_upload_when_request_history_can_retain_the_archive(self):
        self.login("editor")
        url = self.url("create")
        for query in ({}, {"kind": "document"}):
            with self.subTest(query=query):
                warning = "Request activity can keep a separate copy of uploaded files"
                with self.settings(PANDECT_REQUEST_ACTIVITY_ENABLED=True):
                    self.assertContains(self.client.get(url, query), warning)
                with self.settings(PANDECT_REQUEST_ACTIVITY_ENABLED=False):
                    self.assertNotContains(self.client.get(url, query), warning)

    def test_current_access_and_retained_bytes_required_on_every_read(self):
        item = self.upload(response())
        url = self.url("detail", item, kind="document")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.login("outsider")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(
            self.client.get(
                self.url("detail", item, kind="document", case=self.other_case)
            ).status_code,
            404,
        )
        self.login("owner")
        self.client.post(self.url("archive", item, kind="document"))
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            result = self.client.get(url)
            self.assertContains(result, "HTTP 200")
            self.assertIn("no-store", result["Cache-Control"])
        DocumentEvidence.objects.filter(pk=item.pk).update(sha256="0" * 64)
        changed = self.client.get(url)
        self.assertContains(changed, "no longer match")
        self.assertNotContains(changed, "HTTP 200")

    def test_capture_outside_display_timezone_range_keeps_utc(self):
        self.login("viewer")
        for zone, stamp in (
            ("America/Toronto", "0001-01-01T00:00:00Z"),
            ("Pacific/Kiritimati", "9999-12-31T23:59:59Z"),
        ):
            with self.subTest(zone=zone):
                self.client.cookies["pandect_timezone"] = zone
                item = self.upload(response(date=stamp))
                page = self.client.get(self.url("detail", item, kind="document"))
                self.assertContains(page, stamp, count=2)

    def test_revocation_during_preview_failure_withholds_workspace(self):
        self.login("viewer")
        item = self.upload(response(), name="renamed.txt")
        url = self.url("detail", item, kind="document")

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            raise AnalysisError("invalid_warc")

        with patch("document.previews.run_parser", side_effect=revoke):
            result = self.client.get(url)
        self.assertNotContains(result, item.title, status_code=404)

    def test_revocation_during_parse_blocks_the_response_and_original(self):
        item = self.upload(response())
        self.login("viewer")
        url = self.url("detail", item, kind="document")

        def revoke(*args, **kwargs):
            preview = run_parser(*args, **kwargs)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            return preview

        with patch("document.previews.run_parser", side_effect=revoke):
            result = self.client.get(url)
        self.assertNotContains(result, "harbour.example.test", status_code=404)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(
            self.client.get(self.url("download", item, kind="document")).status_code,
            404,
        )
