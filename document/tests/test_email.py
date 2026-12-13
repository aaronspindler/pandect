"""Retained .eml uploads, local extraction and access checks using synthetic mail."""

import gzip
import hashlib
import json
from email.message import EmailMessage
from email.policy import SMTP
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.services import start_run
from core.analysis.tests.testing import file_source
from core.analysis.worker import process_run
from core.case_search.tests.fixtures import indexed
from core.models import CaseAnalysisBatch
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from document.analysis.deterministic import native_text
from document.models import DocumentEvidence


def email_message():
    message = EmailMessage()
    message["From"] = "Synthetic Sender <sender@example.test>"
    message["To"] = "reader@example.test"
    message["Date"] = "Mon, 23 Nov 2026 09:30:00 -0500"
    message["Subject"] = "Café receipt"
    message["Message-ID"] = "<sample@example.test>"
    return message


def manifest_email():
    message = email_message()
    message["X-Mailer"] = "Synthetic writer 3"
    message["User-Agent"] = "Synthetic export 4"
    message.set_content("Primary body")
    message.add_alternative("<p>Alternate only</p>", subtype="html")
    message.add_attachment(
        gzip.compress(b"Compressed only"),
        maintype="application",
        subtype="gzip",
        filename="résumé.gz",
    )
    message.get_payload()[-1]["Content-Location"] = "https://example.test/remote"
    forwarded = EmailMessage()
    forwarded["Subject"] = "Nested only"
    forwarded.set_content("Hidden body")
    forwarded.add_attachment("Nested attachment", filename="hidden.txt")
    message.add_attachment(forwarded, filename="forwarded.eml")
    message.add_attachment("Private notes", filename="<script>alert(1)</script>.txt")
    return message.as_bytes(policy=SMTP)


class EmailParserTests(SimpleTestCase):
    def test_manifest_names_skipped_parts_without_indexing_or_opening_them(self):
        source = file_source(manifest_email(), original_filename="sample.eml")
        result = native_text([source], {})
        self.assertEqual(result["outcome"], "partial")
        (item,) = result["items"]
        manifest = item["email_manifest"]
        expected = [
            ("1.2", "text/html", None),
            ("2", "application/gzip", "résumé.gz"),
            ("3", "message/rfc822", "forwarded.eml"),
            ("4", "text/plain", "<script>alert(1)</script>.txt"),
        ]
        self.assertEqual(
            [(p["path"], p["type"], p["filename"]) for p in manifest["skipped"]],
            expected,
        )
        # The previous reader had only the text and coverage count.
        baseline = item["text"] + item["values"]["Coverage"]
        self.assertFalse(any(name in baseline for _, _, name in expected if name))
        self.assertIn("Subject: =?utf-8?", manifest["headers"])
        self.assertIn("User-Agent: Synthetic export 4", manifest["headers"])
        self.assertIn("filename*=utf-8''", manifest["skipped"][1]["headers"])
        self.assertIn("Primary body", item["text"])
        for private in (
            "Alternate only",
            "Compressed only",
            "Nested only",
            "hidden.txt",
            "Hidden body",
            "Private notes",
        ):
            self.assertNotIn(private, str(item))

    def test_transfer_encoding_whitespace_preserves_decoded_body_and_raw_header(self):
        for encoding, payload in (
            (b"base64 ", b"Q2Fmw6k="),
            (b"quoted-printable\t", b"Caf=C3=A9"),
        ):
            with self.subTest(encoding=encoding):
                header = b"Content-Transfer-Encoding: " + encoding
                original = (
                    b"Subject: sample\r\nContent-Type: text/plain; charset=utf-8\r\n"
                    + header
                    + b"\r\n\r\n"
                    + payload
                )
                preview = run_parser(
                    "document_preview", original, options={"email": True}
                )
                source = file_source(original, original_filename="sample.eml")
                result = native_text([source], {})
                (entry,) = result["items"]
                for item in (preview, entry):
                    self.assertEqual(item["text"], "Subject: sample\n\nCafé")
                    self.assertEqual(item["email_manifest"]["skipped"], [])
                    self.assertIn(header.decode(), item["email_manifest"]["headers"])
                self.assertFalse(preview["partial"])
                self.assertEqual(result["outcome"], "complete")

    def test_conflicts_malformed_headers_and_compression_stay_out_of_the_body(self):
        for header, warning in (
            (
                b"Content-Type: text/plain; name=a.txt\r\n"
                b"Content-Disposition: attachment; filename=b.txt",
                "Conflicting file names",
            ),
            (b"Content-Disposition: inline; filename=a; filename=b", "Unclear MIME"),
            (
                b"Content-Type: text/plain\r\nContent-Type: application/gzip",
                "Repeated Content-Type",
            ),
            (b"Content-Encoding: gzip", "No supported message body"),
            (b"Content-Transfer-Encoding: unknown", "No supported message body"),
            (b"Content-Transfer-Encoding: base64 junk", "Unclear MIME"),
            (
                b"Content-Transfer-Encoding: base64 \r\n"
                b"Content-Transfer-Encoding: 7bit",
                "Repeated Content-Transfer-Encoding",
            ),
        ):
            with self.subTest(header=header):
                parsed = run_parser(
                    "document",
                    b"Date: 23 Nov 2026 09:30:00 -0500\r\nDate: unknown\r\n"
                    b"X-Mailer: test\x00\xff\r\n" + header + b"\r\n\r\nUntrusted body",
                    options={"email": True},
                )
                self.assertTrue(parsed["partial"])
                self.assertIn(warning, parsed["coverage"])
                self.assertIn("Repeated Date", parsed["coverage"])
                self.assertNotIn("Untrusted body", str(parsed))
                manifest = parsed["email_manifest"]
                self.assertIn(
                    "Date: 23 Nov 2026 09:30:00 -0500\nDate: unknown",
                    manifest["headers"],
                )
                self.assertIn(r"test\x00\xff", manifest["headers"])
                self.assertIn(
                    header.decode().replace("\r\n", "\n"), manifest["headers"]
                )
                self.assertIsNone(manifest["skipped"][0]["filename"])

    def test_run_budget_keeps_text_and_reports_omissions(self):
        content = b"Subject: sample\r\n\r\nPlain body"
        sources = [file_source(content, original_filename=f"{i}.eml") for i in range(2)]
        with patch("document.analysis.deterministic.MAX_EMAIL_MANIFEST_BYTES", 60):
            result = native_text(sources, {})
        first, second = result["items"]
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(first["email_manifest"]["skipped"], [])
        self.assertNotIn("email_manifest", second)
        self.assertIn("metadata omitted", second["values"]["Coverage"])
        self.assertEqual(first["text"], second["text"])

    def test_prefers_plain_body_and_excludes_attachments_and_alternates(self):
        message = email_message()
        message.set_content("Synthetic pickup at the café", cte="base64")
        message.add_alternative("<p>Secondary rendering</p>", subtype="html")
        message.add_attachment("Private synthetic attachment", filename="notes.txt")
        original = message.as_bytes(policy=SMTP)
        source = file_source(original, original_filename="Saved.EML")

        result = native_text([source], {})

        self.assertEqual(result["outcome"], "partial")
        (finding,) = result["items"]
        for text in (
            "From: Synthetic Sender <sender@example.test>",
            "To: reader@example.test",
            "Date: Mon, 23 Nov 2026 09:30:00 -0500",
            "Subject: Café receipt",
            "Message-ID: <sample@example.test>",
            "Synthetic pickup at the café",
        ):
            self.assertIn(text, finding["text"])
        self.assertNotIn("Secondary rendering", finding["text"])
        self.assertNotIn("Private synthetic attachment", finding["text"])
        self.assertIn("MIME parts skipped", finding["values"]["Coverage"])
        self.assertEqual(finding["anchors"], [source.anchor()])
        self.assertEqual(finding["values"]["Input SHA-256"], source.item.sha256)
        self.assertEqual(source.item.file.storage.content, original)

    def test_html_only_returns_text_without_resources_or_script_contents(self):
        message = email_message()
        message.set_content(
            '<p>Visible &amp; &lt;literal&gt; <a href="https://example.test/private">link</a></p>'
            '<script>alert("hidden")</script><img src="https://example.test/remote">'
            "<style>.body { display: none }</style>",
            subtype="html",
        )
        parsed = run_parser(
            "document", message.as_bytes(policy=SMTP), options={"email": True}
        )
        self.assertTrue(parsed["partial"])
        self.assertEqual(parsed["body_format"], "Text extracted from HTML")
        self.assertIn("Visible & <literal> link", parsed["text"])
        for hidden in ("https://", "alert", "display: none"):
            self.assertNotIn(hidden, parsed["text"])

    def test_filename_only_attachment_is_excluded_from_body_selection(self):
        message = email_message()
        message.make_mixed()
        attachment = EmailMessage()
        attachment.set_content("Skipped text")
        attachment.set_param("name", "attachment.txt")
        body = EmailMessage()
        body.set_content("Readable body")
        message.attach(attachment)
        message.attach(body)
        result = run_parser(
            "document", message.as_bytes(policy=SMTP), options={"email": True}
        )
        self.assertTrue(result["partial"])
        self.assertIn("Readable body", result["text"])
        self.assertNotIn("Skipped text", result["text"])

    def test_part_header_limit_includes_separators_and_escaped_bytes(self):
        for headers in (
            b"Content-ID: x\r\n" * 5000,
            b"Content-Description: " + b"\xff\x00" * 8500 + b"\r\n",
        ):
            content = (
                b"Subject: sample\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
                b"--B\r\nContent-Disposition: attachment\r\n"
                + headers
                + b"\r\nskip\r\n--B--"
            )
            with (
                self.subTest(size=len(headers)),
                self.assertRaisesMessage(AnalysisError, "email_header_limit"),
            ):
                run_parser("document", content, options={"email": True})

    def test_missing_headers_excessive_headers_and_nested_parts(self):
        content = b"No headers here.\r\n\r\nJust synthetic text."
        parsed = run_parser("document", content, options={"email": True})
        self.assertEqual(parsed["reason"], "email_headers_missing")
        message = email_message()
        message.set_content("Leaf message")
        for _ in range(13):
            container = email_message()
            container.set_content("Outer message")
            container.add_attachment(message)
            message = container
        multipart = (
            b"Subject: example\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
        )
        for content, expected in (
            (b"Subject: " + b"x" * (64 * 1024) + b"\r\n\r\n", "email_header_limit"),
            (
                multipart
                + b"--B\r\nContent-Description: "
                + b"x" * (64 * 1024)
                + b"\r\n\r\nskip\r\n--B--",
                "email_header_limit",
            ),
            (
                multipart + b"--B\r\n\r\nbody\r\n" * 128 + b"--B--",
                "email_structure_limit",
            ),
            (message.as_bytes(policy=SMTP), "email_structure_limit"),
        ):
            with (
                self.subTest(expected=expected),
                self.assertRaises(AnalysisError) as raised,
            ):
                run_parser("document", content, options={"email": True})
            self.assertEqual(raised.exception.code, expected)
        source = file_source(
            message.as_bytes(policy=SMTP), original_filename="deep.eml"
        )
        result = native_text([source], {})
        self.assertEqual(result["outcome"], "unsupported")
        self.assertEqual(
            result["items"][0]["values"]["Status"], "email_structure_limit"
        )
        self.assertEqual(result["items"][0]["anchors"], [source.anchor()])


class EmailIntakeTests(EvidenceViewTestMixin, TestCase):
    def test_saved_manifest_is_private_versioned_and_bound_to_the_parent(self):
        original = manifest_email()
        item = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Sample",
            file=SimpleUploadedFile("saved.eml", original),
        )
        run, _ = start_run(
            self.users["editor"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(item.pk)}],
        )
        with patch("core.analysis.gateway.GatewayClient.request") as gateway:
            process_run(run.pk)
        gateway.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "partial", run.error_code)
        self.assertEqual(run.result.provenance["method_version"], "5")
        (entry,) = run.result.data["items"]
        self.assertIn("email", entry["values"]["Parser"])
        self.assertEqual(
            entry["values"]["Input SHA-256"], hashlib.sha256(original).hexdigest()
        )
        passage = run.result.passages.get()
        self.assertEqual(passage.evidence_id, item.pk)
        self.assertEqual(entry["anchors"], passage.anchors)
        self.assertNotIn("forwarded.eml", passage.text)
        self.assertNotIn("Synthetic writer", passage.text)
        args = [self.case.pk, run.pk]
        detail = reverse("core:analysis:detail", args=args) + "?finding=1"
        export = reverse("core:analysis:download", args=args)
        preview = self.url("detail", item, kind="document")
        self.login("viewer")
        self.assertEqual(
            json.loads(self.client.get(export).content)["result"]["items"], [entry]
        )
        for url in (preview, detail):
            page = self.client.get(url)
            self.assertContains(page, "Skipped email parts (4)")
            self.assertContains(page, "Synthetic writer 3")
            self.assertContains(page, "&lt;script&gt;alert(1)&lt;/script&gt;.txt")
            self.assertNotContains(page, "<script>alert(1)</script>")
            self.assertNotContains(page, 'href="https://example.test/remote"')
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for role in ("viewer", "outsider"):
            self.login(role)
            for url in (detail, export, preview):
                self.assertEqual(self.client.get(url).status_code, 404)
        self.login("owner")
        DocumentEvidence.objects.filter(pk=item.pk).update(sha256="a" * 64)
        self.assertNotContains(self.client.get(detail), "Synthetic writer 3")
        self.assertEqual(self.client.get(export).status_code, 404)

    def test_upload_processing_search_preview_and_download(self):
        message = email_message()
        message.set_content(
            'Synthetic blue door pickup. <script>alert("mail")</script>'
        )
        original = message.as_bytes(policy=SMTP)
        self.login("editor")
        response = self.client.post(
            self.url("create"),
            self.payload(
                "document",
                file=SimpleUploadedFile(
                    "saved.eml", original, content_type="message/rfc822"
                ),
            ),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 201)
        item = DocumentEvidence.objects.get(pk=response.json()["id"])
        self.assertEqual(item.original_filename, "saved.eml")
        self.assertEqual(item.sha256, hashlib.sha256(original).hexdigest())
        self.assertIsNone(item.collected_at)

        batch = CaseAnalysisBatch.objects.get(case=self.case)
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        run = batch.runs.get(operation="native_text")
        process_run(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        self.assertFalse(run.external_processing)

        self.enterContext(
            indexed(
                self.case,
                [("passage", "", source.pk) for source in run.result.passages.all()],
            )
        )
        for role in ("owner", "viewer"):
            self.login(role)
            search = self.client.get(self.url("list"), {"q": "blue door pickup"})
            (row,) = search.context["rows"]
            self.assertEqual(row["id"], item.pk)
            self.assertIn("blue door pickup", row["content_match"]["excerpt"])
            url = self.url("detail", item, kind="document")
            preview = self.client.get(url)
            self.assertContains(preview, "Decoded email text")
            self.assertNotContains(preview, "Skipped email parts")
            self.assertContains(preview, "&lt;script&gt;")
            self.assertNotContains(preview, '<script>alert("mail")</script>')
            download = self.client.get(self.url("download", item, kind="document"))
            self.assertEqual(b"".join(download.streaming_content), original)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_single_upload_uses_the_same_email_path(self):
        message = email_message()
        message.set_content("Synthetic body")
        self.login("owner")
        response = self.client.post(
            self.url("create"),
            self.payload(
                "document",
                file=SimpleUploadedFile("single.eml", message.as_bytes(policy=SMTP)),
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(response["Location"]), "Synthetic body")
