"""Explicit Playwright journeys for evidence intake."""

import hashlib
import sys
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from playwright.sync_api import expect

from audio.models import AudioEvidence
from cases.models import CaseMembership
from config.tests.browser_artifacts import capture_png
from config.tests.browser_base import CaseBrowserTestCase
from core.case_search.tests.fixtures import indexed
from document.models import DocumentEvidence
from image.models import ImageEvidence
from text.models import TextEvidence


class EvidenceIntakeBrowserTests(CaseBrowserTestCase):
    def test_storage_rejection_allows_retry_and_removal(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine) as (_, page),
            ):
                self.sign_in(page)
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(self.url("core:evidence:create", case_id=self.case.pk))
                expect(page.locator("[data-intake-method]:not([open])")).to_have_count(
                    2
                )
                page.get_by_role("link", name="Import records", exact=True).click()
                expect(
                    page.get_by_role("link", name="Import message CSV")
                ).to_be_visible()
                expect(page.locator("[data-intake-method][open]")).to_have_count(1)
                picker = page.locator("#id_file")
                picker.set_input_files(
                    {
                        "name": "capacity.txt",
                        "mimeType": "text/plain",
                        "buffer": b"synthetic",
                    }
                )
                entry = page.locator(".upload-entry")
                with patch(
                    "core.evidence.capacity.disk_usage",
                    return_value=SimpleNamespace(free=0),
                ):
                    page.get_by_role("button", name="Upload file", exact=True).click()
                    expect(entry).to_have_attribute("data-state", "failed")
                expect(entry.locator(".upload-status")).to_contain_text(
                    "insufficient space"
                )
                expect(picker).to_be_enabled()
                expect(
                    entry.get_by_role("button", name="Retry this file")
                ).to_be_enabled()
                entry.get_by_role("button", name="Remove from queue").click()
                expect(entry).to_have_count(0)

    def test_file_upload_and_recovery_without_javascript(self):
        record = self.make_text_record()
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("core:evidence:create", case_id=self.case.pk))
                expect(page.locator("[data-bulk-fallback]")).to_be_visible()
                expect(page.locator("[data-bulk-upload]")).to_be_hidden()
                page.get_by_role("link", name="Upload one file", exact=True).click()
                expect(page).to_have_url(
                    self.url("core:evidence:create", case_id=self.case.pk)
                    + "?kind=document"
                )
                page.get_by_label("Title", exact=True).fill("Keep this proposed title")
                page.get_by_role("button", name="Upload file", exact=True).click()
                expect(page.locator("#id_title")).to_have_value(
                    "Keep this proposed title"
                )
                expect(page.get_by_role("heading", name="Add document")).to_be_visible()
                content = (
                    f"Synthetic source file {engine}.\r\n"
                    "Preserve these original bytes.\n"
                ).encode()
                title = f"No-JavaScript document {engine}"
                page.get_by_label("Title", exact=True).fill(title)
                page.locator("#id_file").set_input_files(
                    {
                        "name": "synthetic-source.txt",
                        "mimeType": "text/plain",
                        "buffer": content,
                    }
                )
                page.get_by_role("button", name="Upload file", exact=True).click()
                expect(
                    page.get_by_role("heading", name=title, exact=True)
                ).to_be_visible()
                self.capture(page, engine, "no-javascript-document")
                with page.expect_download() as event:
                    page.get_by_role(
                        "link", name="Download original", exact=True
                    ).first.click()
                download = event.value
                self.assertEqual(Path(download.path()).read_bytes(), content)
                document = self.db(
                    DocumentEvidence.objects.get, case=self.case, title=title
                )
                self.assertEqual(document.byte_size, len(content))

                page.goto(
                    self.url("core:evidence:create", case_id=self.case.pk)
                    + "?kind=document"
                )
                page.get_by_label("Title", exact=True).fill(f"Separate copy {engine}")
                duplicate_file = {
                    "name": "renamed.txt",
                    "mimeType": "text/plain",
                    "buffer": content,
                }
                page.locator("#id_file").set_input_files(duplicate_file)
                page.get_by_role("button", name="Upload file", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Matching evidence already exists")
                ).to_be_visible()
                expect(page.get_by_label("Title", exact=True)).to_have_value(
                    f"Separate copy {engine}"
                )
                self.capture(page, engine, "duplicate-without-javascript")
                page.locator("#id_file").set_input_files(duplicate_file)
                confirm = page.get_by_role("button", name="Add duplicate anyway")
                confirm.focus()
                confirm.press("Enter")
                expect(
                    page.get_by_role(
                        "heading", name=f"Separate copy {engine}", exact=True
                    )
                ).to_be_visible()

                page.goto(self.evidence_url(record))
                with page.expect_download() as text_original:
                    page.get_by_role(
                        "link", name="Download original", exact=True
                    ).click()
                self.assertEqual(
                    text_original.value.suggested_filename, f"evidence-{record.pk}.txt"
                )
                self.assertEqual(
                    Path(text_original.value.path()).read_bytes(),
                    record.body.encode("utf-8"),
                )

    def test_duplicate_upload_review_and_keyboard_confirmation(self):
        for engine in self.engines:
            original = f"Exact synthetic original {engine}".encode()
            retained = ImageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Earlier <untrusted> source " + "with a long title " * 8,
                file=SimpleUploadedFile("source.png", original),
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.url("core:evidence:create", case_id=self.case.pk))
                page.locator("#id_file").set_input_files(
                    [
                        {
                            "name": "renamed.txt",
                            "mimeType": "text/plain",
                            "buffer": original,
                        },
                        {
                            "name": "different.txt",
                            "mimeType": "text/plain",
                            "buffer": original + b" changed",
                        },
                    ]
                )
                page.get_by_role("button", name="Upload files", exact=True).click()
                duplicate = page.locator('.upload-entry[data-state="duplicate"]')
                expect(duplicate).to_have_count(1)
                expect(page.locator('.upload-entry[data-state="added"]')).to_have_count(
                    1
                )
                expect(duplicate.locator(".notice a")).to_have_count(1)
                self.assertEqual(
                    self.db(
                        DocumentEvidence.objects.filter(
                            case=self.case, sha256=retained.sha256
                        ).count
                    ),
                    0,
                )
                with page.expect_popup() as opened:
                    duplicate.locator(".notice a").click()
                match_page = opened.value
                expect(
                    match_page.get_by_role("heading", name=retained.title, exact=True)
                ).to_be_visible()
                match_page.close()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    capture_png(
                        page,
                        path=str(
                            self.artifacts / f"{engine}-duplicate-review-{width}.png"
                        ),
                        full_page=True,
                    )
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "duplicate-review-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "duplicate-review-forced-colors")
                    page.emulate_media(forced_colors="none")
                page.emulate_media(color_scheme="light")
                duplicate.get_by_label("Title", exact=True).fill(
                    f"Separate source {engine}"
                )
                confirm = duplicate.get_by_role("button", name="Add duplicate anyway")
                confirm.focus()
                confirm.press(
                    "Alt+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Tab"
                )
                page.keyboard.press(
                    "Alt+Shift+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Shift+Tab"
                )
                expect(confirm).to_be_focused()
                self.assertNotEqual(
                    confirm.evaluate("node => getComputedStyle(node).outlineStyle"),
                    "none",
                )
                confirm.press("Enter")
                expect(page.locator('.upload-entry[data-state="added"]')).to_have_count(
                    2
                )
                saved = self.db(
                    DocumentEvidence.objects.get,
                    case=self.case,
                    title=f"Separate source {engine}",
                )
                self.assertEqual(saved.sha256, retained.sha256)
                self.assertEqual(Path(saved.file.path).read_bytes(), original)

    def test_retry_of_a_changed_source_preserves_the_draft_and_saved_record(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(
                    self.url("core:evidence:create", case_id=self.case.pk)
                    + "?kind=text"
                )
                token = page.locator('input[name="submission_id"]').input_value()
                saved = self.db(
                    TextEvidence.objects.create,
                    case=self.case,
                    uploaded_by=self.owner,
                    submission_id=token,
                    title=f"Statement {engine}",
                    source="First witness",
                    body="The north gate was open.",
                )
                page.get_by_label("Title", exact=True).fill(saved.title)
                page.get_by_label("Original text", exact=True).fill(saved.body)
                page.locator("[data-additional-evidence-details] summary").click()
                source = page.get_by_label("Source", exact=True)
                source.fill("Another witness")
                page.get_by_role("button", name="Save text", exact=True).click()
                warning = page.locator("[data-error-summary]")
                expect(warning).to_be_focused()
                expect(warning).to_contain_text("The saved details differ (Source)")
                expect(source).to_have_value("Another witness")
                link = warning.get_by_role("link", name="Open saved evidence")
                self.assertIn(str(saved.pk), link.get_attribute("href"))
                self.capture(page, engine, "changed-submission")
                source.fill(saved.source)
                page.get_by_role("button", name="Check submission again").press("Enter")
                expect(page.locator(".original-text")).to_have_text(saved.body)
                self.assertIn(str(saved.pk), page.url)
                self.assertEqual(
                    self.db(TextEvidence.objects.get, submission_id=token).source,
                    saved.source,
                )

    def test_changed_file_receipt_links_to_saved_details_and_stops_retries(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.url("core:evidence:create", case_id=self.case.pk))
                name = f"statement-{engine}.txt"
                original = f"Provenance review {engine}".encode()
                page.locator("#id_file").set_input_files(
                    {"name": name, "mimeType": "text/plain", "buffer": original}
                )
                entry = page.locator(".upload-entry")
                submission_id = (
                    entry.locator(".upload-status")
                    .get_attribute("id")
                    .removeprefix("status-")
                )
                committed = self.db(
                    DocumentEvidence.objects.create,
                    case=self.case,
                    uploaded_by=self.owner,
                    submission_id=submission_id,
                    title=name,
                    source="Corrected source",
                    file=SimpleUploadedFile(name, original, content_type="text/plain"),
                )
                page.get_by_role("button", name="Upload file", exact=True).click()
                expect(entry).to_have_attribute("data-state", "conflict")
                expect(entry).to_contain_text("saved details differ")
                link = entry.get_by_role("link", name="Review saved evidence")
                expect(link).to_have_attribute(
                    "href",
                    self.url(
                        "core:evidence:detail",
                        case_id=self.case.pk,
                        kind="document",
                        evidence_id=committed.pk,
                    ).removeprefix(self.live_server_url),
                )
                expect(
                    entry.get_by_role("button", name="Retry this file")
                ).to_have_count(0)
                entry.get_by_role("button", name="Remove from queue").click()
                expect(entry).to_have_count(0)

    def test_uncertain_commit_retry_and_proxy_size_limit_recovery(self):
        for engine in self.engines:
            original = (
                f"Synthetic original with interrupted confirmation {engine}.".encode()
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                upload_url = self.url("core:evidence:create", case_id=self.case.pk)
                bulk_url = self.url("core:evidence:create", case_id=self.case.pk)
                page.goto(bulk_url)
                page.locator(".bulk-shared-details>summary").click()
                page.locator("#id_source").fill("Original shared source")
                page.locator("#id_file").set_input_files(
                    {
                        "name": f"interrupted-{engine}.txt",
                        "mimeType": "text/plain",
                        "buffer": original,
                    }
                )
                entry = page.locator(".upload-entry")
                expect(entry).to_have_count(1)
                title = f"Interrupted confirmation {engine}"
                entry.get_by_label("Title", exact=True).fill(title)
                files_before = {
                    path.relative_to(self.media_directory.name).as_posix()
                    for path in Path(self.media_directory.name).rglob("*")
                    if path.is_file()
                }
                self.interrupted_statuses = []
                self.interrupted_details = []

                def commit_then_abort(route, *, original=original):
                    # Fetch reaches the real view and commits its transaction;
                    # only the browser's confirmation is deliberately lost.
                    body = route.request.post_data_buffer or b""
                    headers = route.request.headers.copy()
                    if original not in body:
                        # macOS WebKit omits file bytes from routed multipart
                        # request bodies. Preserve the captured fields (including
                        # the actual queue submission UUID) and authentication/
                        # CSRF headers, restoring only the same selected fixture
                        # file through Django's standard multipart encoder.
                        message = BytesParser(policy=policy.default).parsebytes(
                            (
                                f"Content-Type: {headers['content-type']}\r\n"
                                "MIME-Version: 1.0\r\n\r\n"
                            ).encode("ascii")
                            + body
                        )
                        fields = {}
                        for part in message.iter_parts():
                            name = part.get_param("name", header="content-disposition")
                            filename = part.get_filename()
                            if filename is not None:
                                fields[name] = SimpleUploadedFile(
                                    filename,
                                    original,
                                    content_type=part.get_content_type(),
                                )
                            else:
                                fields[name] = part.get_payload(decode=True).decode(
                                    "utf-8"
                                )
                        body = encode_multipart(BOUNDARY, fields)
                        headers.pop("content-length", None)
                        headers["content-type"] = MULTIPART_CONTENT
                    response = route.fetch(
                        headers=headers, post_data=body, timeout=10000
                    )
                    self.interrupted_statuses.append(response.status)
                    if response.status != 201:
                        self.interrupted_details.append(
                            {
                                "response": response.json(),
                                "request_bytes": len(
                                    route.request.post_data_buffer or b""
                                ),
                                "has_original": (
                                    original in (route.request.post_data_buffer or b"")
                                ),
                            }
                        )
                    route.abort("failed")

                page.route(upload_url, commit_then_abort)
                page.get_by_role("button", name="Upload file", exact=True).click()
                expect(entry).to_have_attribute("data-state", "unknown", timeout=15000)
                expect(entry.locator(".upload-status")).to_contain_text("interrupted")
                expect(entry.get_by_label("Title", exact=True)).to_be_disabled()
                expect(page.locator("#id_file")).to_be_disabled()
                page.locator("#id_source").fill("Later shared source")
                expect(entry.locator('[data-field-name="source"]')).to_have_value(
                    "Original shared source"
                )
                expect(
                    entry.get_by_role(
                        "button",
                        name="Remove from queue",
                        exact=True,
                        include_hidden=True,
                    )
                ).to_be_hidden()
                self.assertEqual(
                    self.interrupted_statuses, [201], self.interrupted_details
                )
                committed = self.db(
                    DocumentEvidence.objects.get, case=self.case, title=title
                )
                committed_id = committed.pk
                submission_id = committed.submission_id
                original_key = committed.file.name
                original_checksum = committed.sha256
                files_after_commit = {
                    path.relative_to(self.media_directory.name).as_posix()
                    for path in Path(self.media_directory.name).rglob("*")
                    if path.is_file()
                }
                self.assertEqual(len(files_after_commit - files_before), 1)
                self.capture(page, engine, "upload-confirmation-interrupted")

                page.unroute(upload_url, commit_then_abort)
                entry.get_by_role("button", name="Retry this file", exact=True).click()
                expect(entry).to_have_attribute("data-state", "added")
                self.assertEqual(
                    self.db(
                        DocumentEvidence.objects.filter(
                            case=self.case, title=title
                        ).count
                    ),
                    1,
                )
                retried = self.db(
                    DocumentEvidence.objects.get, case=self.case, title=title
                )
                self.assertEqual(retried.pk, committed_id)
                self.assertEqual(retried.submission_id, submission_id)
                self.assertEqual(retried.file.name, original_key)
                self.assertEqual(retried.sha256, original_checksum)
                self.assertEqual(retried.source, "Original shared source")
                self.assertEqual(
                    {
                        path.relative_to(self.media_directory.name).as_posix()
                        for path in Path(self.media_directory.name).rglob("*")
                        if path.is_file()
                    },
                    files_after_commit,
                )

                page.goto(bulk_url)
                page.locator("#id_file").set_input_files(
                    {
                        "name": f"proxy-rejected-{engine}.txt",
                        "mimeType": "text/plain",
                        "buffer": (
                            f"Synthetic original rejected before Django {engine}."
                        ).encode(),
                    }
                )
                entry = page.locator(".upload-entry")
                proxy_title = f"Proxy rejected original {engine}"
                entry.get_by_label("Title", exact=True).fill(proxy_title)

                def reject_at_proxy(route):
                    route.fulfill(
                        status=413,
                        content_type="text/html",
                        body="<html><body>Request body too large</body></html>",
                    )

                page.route(upload_url, reject_at_proxy)
                page.get_by_role("button", name="Upload file", exact=True).click()
                expect(entry).to_have_attribute("data-state", "failed")
                expect(entry.locator(".upload-status")).to_contain_text(
                    "server's upload limit"
                )
                expect(entry.get_by_label("Title", exact=True)).to_be_enabled()
                expect(
                    entry.get_by_role("button", name="Retry this file", exact=True)
                ).to_be_enabled()
                self.assertFalse(
                    self.db(
                        DocumentEvidence.objects.filter(
                            case=self.case, title=proxy_title
                        ).exists
                    )
                )
                self.capture(page, engine, "proxy-upload-limit")
                page.unroute(upload_url, reject_at_proxy)
                reviewed_title = f"Reviewed proxy rejection {engine}"
                entry.get_by_label("Title", exact=True).fill(reviewed_title)
                entry.get_by_role("button", name="Retry this file", exact=True).click()
                expect(entry).to_have_attribute("data-state", "added")
                self.assertEqual(
                    self.db(
                        DocumentEvidence.objects.filter(
                            case=self.case, title=reviewed_title
                        ).count
                    ),
                    1,
                )

    @override_settings(PANDECT_MAX_BATCH_FILES=4, PANDECT_MAX_FILE_BYTES=128)
    def test_bulk_files_shared_details_append_pause_and_validation(self):
        self.enterContext(indexed(self.case, []))
        originals = [
            {"name": "report.txt", "mimeType": "text/plain", "buffer": b"Report bytes"},
            {"name": "photo.png", "mimeType": "image/png", "buffer": b"Image bytes"},
            {"name": "sound.wav", "mimeType": "audio/wav", "buffer": b"Audio bytes"},
        ]
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                files = [
                    {
                        **item,
                        "name": f"{engine}-{item['name']}",
                        "buffer": engine.encode() + item["buffer"],
                    }
                    for item in originals
                ]
                page.goto(self.url("core:evidence:list", case_id=self.case.pk))
                add_evidence = page.locator(".evidence-list-heading").get_by_role(
                    "link", name="Add evidence", exact=True
                )
                intake_url = self.url("core:evidence:create", case_id=self.case.pk)
                intake_path = urlsplit(intake_url).path
                expect(add_evidence).to_have_attribute("href", intake_path)
                query = page.get_by_role("searchbox", name="Search evidence content")
                query.fill("Interview")
                expect(add_evidence).to_have_attribute(
                    "href", f"{intake_path}?q=Interview"
                )
                query.fill("")
                expect(add_evidence).to_have_attribute("href", intake_path)
                add_evidence.click()
                expect(page).to_have_url(intake_url)
                expect(
                    page.get_by_role("heading", name="Add evidence", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Add text", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role(
                        "link", name="Import vehicle locations", exact=True
                    )
                ).to_be_visible()
                expect(page.locator("[data-bulk-fallback]")).to_be_hidden()
                expect(page.locator("#upload-queue")).to_be_hidden()
                expect(page.locator("[data-upload-actions]")).to_be_hidden()
                expect(page.locator("[data-stop-uploads]")).to_be_hidden()
                self.capture(page, engine, "add-evidence-empty")
                picker = page.locator("#id_file")
                picker.set_input_files(files + files[:2])
                expect(page.locator(".upload-entry")).to_have_count(0)
                expect(page.locator("[data-upload-status]")).to_be_visible()
                expect(page.locator("[data-upload-status]")).to_contain_text(
                    "room for 4 more files"
                )
                expect(page.locator("[data-upload-actions]")).to_be_hidden()
                shared = page.locator("[data-shared-details]")
                page.locator(".bulk-shared-details>summary").click()
                shared.get_by_label("Source", exact=True).fill("Batch source")
                shared.get_by_label("Source URL", exact=True).fill(
                    "https://example.com/source"
                )
                shared.get_by_label("Source description", exact=True).fill(
                    "Synthetic collection"
                )
                shared.get_by_label("Source collected at (UTC)").fill(
                    "2026-10-26T12:30"
                )
                picker.set_input_files(files[:2])
                entries = page.locator(".upload-entry")
                expect(entries).to_have_count(2)
                expect(page.locator("#upload-queue")).to_be_visible()
                expect(page.locator("[data-upload-actions]")).to_be_visible()
                expect(page.locator("[data-stop-uploads]")).to_be_hidden()
                first, second = entries.nth(0), entries.nth(1)
                first.get_by_text("Source details", exact=True).click()
                first.get_by_label("Source", exact=True).fill("Individual witness")
                second.get_by_text("Source details", exact=True).click()
                second.get_by_label("Source", exact=True).fill("")
                second.get_by_label("Source URL", exact=True).fill("invalid-url")
                picker.set_input_files(files[2])
                expect(entries).to_have_count(3)
                third = entries.nth(2)
                third.get_by_text("Source details", exact=True).click()
                third.get_by_label("Source", exact=True).fill("Temporary override")
                third.get_by_role("button", name="Reset to shared details").click()
                shared.get_by_label("Source", exact=True).fill("Reviewed batch source")
                expect(first.get_by_label("Source", exact=True)).to_have_value(
                    "Individual witness"
                )
                expect(second.get_by_label("Source", exact=True)).to_have_value("")
                expect(third.get_by_label("Source", exact=True)).to_have_value(
                    "Reviewed batch source"
                )
                for index, category in enumerate(("document", "image", "audio")):
                    expect(entries.nth(index).get_by_label("Category")).to_have_value(
                        category
                    )
                    expect(entries.nth(index).get_by_label("Title")).to_have_value(
                        files[index]["name"]
                    )
                picker.set_input_files(files[:2])
                expect(entries).to_have_count(3)
                expect(page.locator("[data-upload-status]")).to_contain_text(
                    "room for 1 more file"
                )
                page.locator(".bulk-shared-details>summary").click()
                for details in entries.locator("details").all():
                    details.locator("summary").click()
                title = first.get_by_label("Title", exact=True)
                title.focus()
                title.press(
                    "Alt+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Tab"
                )
                expect(first.get_by_label("Category")).to_be_focused()
                self.assertNotEqual(
                    first.get_by_label("Category").evaluate(
                        "node => getComputedStyle(node).outlineStyle"
                    ),
                    "none",
                )
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("window.scrollTo(0, 0)")
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"bulk-files-{width}-{height}")
                    if width == 390:
                        capture_png(
                            page,
                            path=str(self.artifacts / f"{engine}-bulk-files-full.png"),
                            full_page=True,
                        )
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "bulk-files-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "bulk-files-forced-colors")
                    page.emulate_media(forced_colors="none")
                page.emulate_media(color_scheme="light")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 1441
                )
                self.capture(page, engine, "bulk-files-200-percent-text")
                page.evaluate("document.documentElement.style.fontSize = ''")
                upload_url = self.url("core:evidence:create", case_id=self.case.pk)

                def pause_first(route, *, picker=picker, shared=shared):
                    expect(picker).to_be_disabled()
                    self.assertTrue(shared.evaluate("node => node.disabled"))
                    page.get_by_role("button", name="Stop after this file").click()
                    route.continue_()

                page.route(upload_url, pause_first, times=1)
                page.get_by_role("button", name="Upload files", exact=True).click()
                expect(first).to_have_attribute("data-state", "added")
                expect(page.locator("[data-upload-status]")).to_contain_text("paused")
                expect(second).to_have_attribute("data-state", "ready")
                page.locator(".bulk-shared-details>summary").click()
                shared.get_by_label("Source", exact=True).fill("After first upload")
                expect(first.locator('[data-field-name="source"]')).to_have_value(
                    "Individual witness"
                )
                expect(third.locator('[data-field-name="source"]')).to_have_value(
                    "After first upload"
                )
                page.get_by_role("button", name="Upload files", exact=True).click()
                expect(second).to_have_attribute("data-state", "failed")
                expect(third).to_have_attribute("data-state", "added")
                expect(page.locator("[data-upload-status]")).to_contain_text("1 failed")
                expect(
                    first.get_by_role("link", name="View evidence")
                ).to_have_attribute("target", "_blank")
                page.get_by_role("button", name="Show failed files").click()
                expect(first).to_be_hidden()
                expect(second).to_be_visible()
                expect(third).to_be_hidden()
                page.get_by_role("button", name="Show all files").click()
                expect(first).to_be_visible()
                self.capture(page, engine, "bulk-source-validation")
                expect(second.get_by_label("Source URL", exact=True)).to_be_visible()
                expect(second.locator(".upload-status")).to_contain_text("Source URL:")
                second.get_by_label("Source URL", exact=True).fill(
                    "https://example.com/corrected"
                )
                second.get_by_role("button", name="Retry this file").click()
                expect(second).to_have_attribute("data-state", "added")
                expect(
                    page.get_by_role("link", name="Start another batch")
                ).to_be_visible()
                # Another selection of the same original needs explicit review.
                picker.set_input_files(files[0])
                expect(entries).to_have_count(4)
                expect(
                    page.get_by_role("link", name="Start another batch")
                ).to_be_hidden()
                page.get_by_role("button", name="Upload files", exact=True).click()
                expect(entries.nth(3)).to_have_attribute("data-state", "duplicate")
                entries.nth(3).get_by_role(
                    "button", name="Add duplicate anyway"
                ).click()
                expect(entries.nth(3)).to_have_attribute("data-state", "added")
                expect(page.locator("[data-upload-status]")).to_contain_text(
                    "4 of 4 files added"
                )
                for model, filename, source, original in (
                    (
                        DocumentEvidence,
                        files[0]["name"],
                        "Individual witness",
                        files[0],
                    ),
                    (ImageEvidence, files[1]["name"], "", files[1]),
                    (AudioEvidence, files[2]["name"], "After first upload", files[2]),
                ):
                    record = self.db(
                        model.objects.get,
                        case=self.case,
                        original_filename=filename,
                        source=source,
                    )
                    self.assertEqual(
                        record.sha256, hashlib.sha256(original["buffer"]).hexdigest()
                    )
                    self.assertEqual(record.uploaded_by_id, self.owner.pk)
                    self.assertEqual(
                        record.collected_at.isoformat(), "2026-10-26T12:30:00+00:00"
                    )
                    self.assertEqual(
                        Path(record.file.path).read_bytes(), original["buffer"]
                    )
                page.get_by_role("link", name="Start another batch").click()
                expect(page.locator(".upload-entry")).to_have_count(0)
                expect(page.locator("#upload-queue")).to_be_hidden()
                expect(page.locator("[data-upload-actions]")).to_be_hidden()

    @override_settings(PANDECT_MAX_FILE_BYTES=16)
    def test_bulk_invalid_files_removal_and_access_removed_between_uploads(self):
        for engine in self.engines:
            editor = self.make_user(f"bulk-editor-{engine}")
            membership = CaseMembership.objects.create(
                case=self.case, user=editor, role="editor"
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, editor)
                page.goto(self.url("core:evidence:create", case_id=self.case.pk))
                picker = page.locator("#id_file")
                picker.set_input_files(
                    [
                        {"name": "empty.txt", "mimeType": "text/plain", "buffer": b""},
                        {
                            "name": "large.txt",
                            "mimeType": "text/plain",
                            "buffer": b"x" * 17,
                        },
                    ]
                )
                entries = page.locator(".upload-entry")
                expect(
                    page.locator('.upload-entry[data-state="failed"]')
                ).to_have_count(2)
                expect(page.get_by_role("button", name="Upload files")).to_be_disabled()
                expect(
                    page.get_by_role("button", name="Retry this file")
                ).to_have_count(0)
                for _ in range(2):
                    entries.first.get_by_role(
                        "button", name="Remove from queue"
                    ).click()
                expect(entries).to_have_count(0)
                expect(page.locator("#upload-queue")).to_be_hidden()
                expect(page.locator("[data-upload-actions]")).to_be_hidden()
                expect(picker).to_be_focused()
                picker.set_input_files(
                    [
                        {
                            "name": f"{engine}-{i}.txt",
                            "mimeType": "text/plain",
                            "buffer": f"{engine}-{i}".encode(),
                        }
                        for i in range(3)
                    ]
                )

                def pause_first(route):
                    page.get_by_role("button", name="Stop after this file").click()
                    route.continue_()

                page.route(
                    self.url("core:evidence:create", case_id=self.case.pk),
                    pause_first,
                    times=1,
                )
                page.get_by_role("button", name="Upload files").click()
                expect(entries.first).to_have_attribute("data-state", "added")
                expect(page.locator("[data-upload-status]")).to_contain_text("paused")
                self.db(membership.delete)
                page.get_by_role("button", name="Upload files").click()
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                expect(entries).to_have_count(0)
                expect(picker).to_have_count(0)
                self.assertEqual(
                    self.db(DocumentEvidence.objects.filter(uploaded_by=editor).count),
                    1,
                )
