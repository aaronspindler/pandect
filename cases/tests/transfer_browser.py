"""Walk private case packages through native and enhanced transfer pages."""

import hashlib
import re
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryFile
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.utils import timezone
from playwright.sync_api import expect

from cases.models import Case
from cases.transfer_archive import generate_identity, tools_available, write_package
from cases.transfer_graph import capture
from cases.transfer_models import CaseTransfer
from cases.transfer_tasks import run_case_transfer
from config.tests.browser_base import BrowserTestCase
from text.models import TextEvidence


class CaseDeletionStatusBrowserTests(BrowserTestCase):
    artifact_subdirectory = "case-deletion-status"

    def test_owner_can_reopen_pending_deletion_from_case_list(self):
        self.owner = self.make_user("case-deletion-owner")
        for engine in self.engines:
            case = Case.objects.create(owner=self.owner, name=f"{engine} investigation")
            with (
                self.subTest(engine=engine),
                patch("cases.views.CASE_DELETION_WEB_ROWS", 0),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("cases:case_delete", case_id=case.pk))
                page.get_by_label("I understand and want to continue.").check()
                page.get_by_role("button", name="Permanently delete case").press(
                    "Enter"
                )
                expect(page.get_by_text("Deletion pending", exact=True)).to_be_visible()
                page.get_by_role("link", name="Back to all cases").press("Enter")
                case_link = page.get_by_role("link", name=re.compile(case.name))
                expect(case_link).to_contain_text("Deletion pending")
                case_link.press("Enter")
                expect(
                    page.get_by_role("heading", name=f"Delete {case.name}")
                ).to_be_visible()
                self.capture(page, engine, "pending-case-deletion")
            # Keep the other engine's case outside the installation-wide slot.
            Case.objects.filter(pk=case.pk).update(deletion_requested_at=None)


@skipUnless(tools_available(), "Install age and age-keygen for case transfer.")
class CaseTransferBrowserTests(BrowserTestCase):
    artifact_subdirectory = "case-transfer"

    def source_package(self, actor):
        source = Case.objects.create(owner=actor, name="Local investigation")
        TextEvidence.objects.create(
            case=source,
            uploaded_by=actor,
            title="Retained interview",
            body="Synthetic local case evidence.",
        )
        graph, files = capture(source)
        self.assertEqual(files, [])
        code, recipient = generate_identity()
        with TemporaryFile() as encrypted:
            write_package(
                encrypted,
                recipient,
                {
                    "snapshot_at": timezone.now().isoformat(),
                    "revision": "browser-test",
                    "graph": graph,
                },
                files,
                None,
                settings.PANDECT_CASE_TRANSFER_MAX_BYTES,
            )
            encrypted.seek(0)
            package = encrypted.read()
        source_id = source.pk
        # This test server represents the receiving installation. Its only
        # source case material is the package created for the fixture above.
        source.delete()
        self.enterContext(
            self.settings(
                PANDECT_CASE_TRANSFER_TRUSTED_SHA256={
                    hashlib.sha256(package).hexdigest()
                }
            )
        )
        return source_id, code, package

    def run_worker(self, direction):
        attempt = CaseTransfer.objects.filter(
            actor=self.owner, direction=direction
        ).latest("created_at")
        run_case_transfer.call(str(attempt.pk))

    def enable_transfer(self):
        wrapping_code, _ = generate_identity()
        self.enterContext(
            self.settings(
                PANDECT_CASE_TRANSFER_ENABLED=True,
                PANDECT_CASE_TRANSFER_IDENTITY_KEY=wrapping_code,
            )
        )

    def test_recovery_code_copy_confirms_and_offers_manual_fallback(self):
        self.enable_transfer()
        self.owner = self.make_user("copy-owner")
        for engine in self.engines:
            case = Case.objects.create(owner=self.owner, name=f"Copy test {engine}")
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, self.owner)
                # Exercise the copy control without changing the system clipboard.
                page.add_init_script("""
                    Object.defineProperty(navigator, "clipboard", {value:{
                      async writeText(text) {
                        if (window.copied) throw new Error("Permission denied");
                        const code = document.getElementById("case-transfer-recovery");
                        window.copied = text === code.value;
                      }
                    }});
                """)
                page.goto(self.url("cases:transfer_export", case_id=case.pk))
                page.get_by_role("button", name="Prepare export").press("Enter")
                copy = page.get_by_role("button", name="Copy recovery code")
                copy.press("Enter")
                expect(page.get_by_text("Recovery code copied.")).to_be_visible()
                self.assertTrue(page.evaluate("window.copied"))
                copy.press("Enter")
                expect(
                    page.get_by_text("Select and copy the recovery code manually.")
                ).to_be_visible()
                self.db(self.run_worker, CaseTransfer.Direction.EXPORT)

    def test_keyboard_import_and_export_use_native_forms(self):
        self.enable_transfer()
        self.owner = self.make_user("receiving-owner")
        source_owner = self.make_user("source-owner")
        for engine in self.engines:
            source_id, code, package = self.source_package(source_owner)
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.get_by_role("link", name="Import case").press("Enter")
                expect(page.get_by_text("Maximum package size")).to_be_visible()
                page.get_by_role("button", name="Start import").press("Enter")
                page.get_by_label("Case package", exact=True).set_input_files(
                    {
                        "name": "local.pandect",
                        "mimeType": "application/octet-stream",
                        "buffer": package,
                    }
                )
                page.get_by_role("button", name="Upload package").press("Enter")
                page.get_by_label("Recovery code").fill(code)
                page.get_by_role("button", name="Verify package").press("Enter")
                expect(page.get_by_text("Queued", exact=True)).to_be_visible()
                self.db(self.run_worker, CaseTransfer.Direction.IMPORT)
                page.get_by_role("link", name="Refresh status").press("Enter")
                expect(
                    page.get_by_role("heading", name="Review import")
                ).to_be_visible()
                expect(page.get_by_text("You will own this case.")).to_be_visible()
                page.get_by_label("Case name").fill("Hosted investigation")
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"import-review-{width}x{height}")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "import-review-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "import-review-forced-colors")
                page.get_by_role("button", name="Import case", exact=True).press(
                    "Enter"
                )
                expect(page.get_by_text("Importing", exact=True)).to_be_visible()
                self.db(self.run_worker, CaseTransfer.Direction.IMPORT)
                page.get_by_role("link", name="Refresh status").press("Enter")
                page.get_by_role("link", name="Open case").press("Enter")
                expect(
                    page.get_by_role("heading", name="Case overview")
                ).to_be_visible()
                page.get_by_role("link", name="View import receipt").press("Enter")
                expect(
                    page.get_by_role("heading", name="Case import receipt")
                ).to_be_visible()
                case = self.db(Case.objects.get, pk=source_id)
                self.assertEqual(case.name, "Hosted investigation")
                self.assertEqual(case.owner_id, self.owner.pk)
                self.assertFalse(case.external_ai_enabled)
                self.assertFalse(self.db(case.memberships.exists))

                page.get_by_role("link", name="Case settings").press("Enter")
                page.get_by_role("link", name="Export case", exact=True).press("Enter")
                page.get_by_role("button", name="Prepare export").press("Enter")
                expect(page.get_by_label("Recovery code")).to_have_value(
                    re.compile(r"^AGE-SECRET")
                )
                page.get_by_role("link", name="Continue to export status").press(
                    "Enter"
                )
                expect(page.get_by_text("Queued", exact=True)).to_be_visible()
                self.db(self.run_worker, CaseTransfer.Direction.EXPORT)
                page.get_by_role("link", name="Refresh status").press("Enter")
                with page.expect_download() as event:
                    page.get_by_role("link", name="Download case package").press(
                        "Enter"
                    )
                self.assertEqual(
                    event.value.suggested_filename, f"case-{source_id}.pandect"
                )
                self.assertTrue(
                    Path(event.value.path())
                    .read_bytes()
                    .startswith(b"age-encryption.org/v1\n")
                )

    def test_work_status_updates_to_the_review_without_a_page_reload(self):
        self.enable_transfer()
        self.owner = self.make_user("receiving-owner")
        for engine in self.engines:
            attempt = CaseTransfer.objects.create(
                actor=self.owner,
                direction=CaseTransfer.Direction.IMPORT,
                status=CaseTransfer.Status.QUEUED,
                expires_at=timezone.now() + timedelta(hours=1),
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.url("cases:transfer_status", job_id=attempt.pk))
                expect(page.get_by_text("Queued", exact=True)).to_be_visible()
                self.db(
                    CaseTransfer.objects.filter(pk=attempt.pk).update,
                    status=CaseTransfer.Status.READY,
                    manifest={"name": "Synthetic review", "snapshot_at": ""},
                )
                expect(page.get_by_role("heading", name="Review import")).to_be_visible(
                    timeout=10_000
                )
                expect(page.locator("#transfer-announcement")).to_have_text("Ready")

    def test_failed_automatic_status_updates_offer_a_manual_refresh(self):
        self.enable_transfer()
        self.owner = self.make_user("receiving-owner")
        for engine in self.engines:
            attempt = CaseTransfer.objects.create(
                actor=self.owner,
                direction=CaseTransfer.Direction.IMPORT,
                status=CaseTransfer.Status.QUEUED,
                expires_at=timezone.now() + timedelta(hours=1),
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.clock.install()
                page.add_init_script("""(() => {
                    const fetchStatus = window.fetch;
                    window.fetch = (url, options) => {
                        if (options?.headers?.["X-Pandect-Live"] === "1") {
                            return Promise.resolve(new Response(null, {status: 503}));
                        }
                        return fetchStatus(url, options);
                    };
                })();""")
                page.goto(self.url("cases:transfer_status", job_id=attempt.pk))
                expect(page.get_by_text("Queued", exact=True)).to_be_visible()
                page.clock.run_for(20_000)
                status = page.locator("#transfer-announcement")
                expect(status).to_contain_text("Automatic updates paused")
                expect(status).not_to_have_class(re.compile(r"\bvisually-hidden\b"))

                self.db(
                    CaseTransfer.objects.filter(pk=attempt.pk).update,
                    status=CaseTransfer.Status.READY,
                    manifest={"name": "Synthetic review", "snapshot_at": ""},
                )
                page.get_by_role("link", name="Refresh status").press("Enter")
                review = page.get_by_role("heading", name="Review import")
                expect(review).to_be_visible()

    def test_chunked_import_recovers_when_accepted_responses_are_lost(self):
        self.enable_transfer()
        self.owner = self.make_user("receiving-owner")
        source_owner = self.make_user("source-owner")
        chunk_size = 512
        self.enterContext(
            patch("core.evidence.uploads.TRANSFER_CHUNK_BYTES", chunk_size)
        )
        for engine in self.engines:
            source_id, code, package = self.db(self.source_package, source_owner)
            self.assertGreater(len(package), chunk_size)
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                requests = []
                responses = []
                page.on(
                    "request", lambda request, events=requests: events.append(request)
                )
                page.on(
                    "response",
                    lambda response, events=responses: events.append(response),
                )
                page.add_init_script(
                    """
                    (() => {
                      const fetchOriginal = window.fetch;
                      const dropped = new Set();
                      let staleOffset;
                      window.fetch = async (url, options) => {
                        const response = await fetchOriginal(url, options);
                        if (!String(url).endsWith("/upload-chunk/") || !response.ok) {
                          return response;
                        }
                        if (options?.method !== "POST") {
                          if (staleOffset === undefined) return response;
                          const previous = {
                            received: staleOffset, complete: false, next: null,
                          };
                          staleOffset = undefined;
                          return new Response(JSON.stringify(previous), {
                            headers: response.headers,
                          });
                        }
                        const offset = options.headers["X-Pandect-Upload-Offset"];
                        const {complete} = await response.clone().json();
                        if ((offset === "0" || complete) && !dropped.has(offset)) {
                          dropped.add(offset);
                          if (complete) staleOffset = Number(offset);
                          throw new TypeError("Simulate losing an accepted response");
                        }
                        return response;
                      };
                    })();
                    """
                )
                self.sign_in(page)
                page.get_by_role("link", name="Import case").click()
                page.get_by_role("button", name="Start import").click()
                page.get_by_label("Case package", exact=True).set_input_files(
                    {
                        "name": "local.pandect",
                        "mimeType": "application/octet-stream",
                        "buffer": package,
                    }
                )
                page.get_by_role("button", name="Upload package").click()
                expect(
                    page.get_by_role("progressbar", name="Case package upload progress")
                ).to_be_visible()
                expect(page.get_by_label("Recovery code")).to_be_visible()
                chunk_requests = [
                    request
                    for request in requests
                    if request.url.endswith("/upload-chunk/")
                ]
                offsets = [
                    int(request.headers["x-pandect-upload-offset"])
                    for request in chunk_requests
                    if request.method == "POST"
                ]
                expected_offsets = list(range(0, len(package), chunk_size))
                self.assertEqual(offsets, [*expected_offsets, expected_offsets[-1]])
                self.assertEqual(
                    sum(request.method == "GET" for request in chunk_requests), 4
                )
                self.assertEqual(
                    sum(
                        response.url.endswith("/upload-chunk/")
                        and response.status == 409
                        for response in responses
                    ),
                    1,
                )

                page.get_by_label("Recovery code").fill(code)
                page.get_by_role("button", name="Verify package").click()
                expect(page.get_by_text("Queued", exact=True)).to_be_visible()
                self.db(self.run_worker, CaseTransfer.Direction.IMPORT)
                expect(page.get_by_role("heading", name="Review import")).to_be_visible(
                    timeout=10_000
                )
                page.get_by_role("button", name="Import case", exact=True).click()
                expect(page.get_by_text("Importing", exact=True)).to_be_visible()
                self.db(self.run_worker, CaseTransfer.Direction.IMPORT)
                expect(page.get_by_role("link", name="Open case")).to_be_visible(
                    timeout=10_000
                )
                case = self.db(Case.objects.get, pk=source_id)
                self.assertEqual(case.owner_id, self.owner.pk)

    def test_import_returns_to_the_live_case_filter(self):
        self.enable_transfer()
        self.owner = self.make_user("receiving-owner")
        self.db(Case.objects.create, owner=self.owner, name="North warehouse")
        self.db(Case.objects.create, owner=self.owner, name="South warehouse")
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                search = page.get_by_role("searchbox", name="Search cases")
                excluded_case = page.get_by_role("link", name="South warehouse")
                expect(excluded_case).to_be_visible()
                search.fill("North")
                expect(excluded_case).to_have_count(0)
                page.get_by_role("link", name="Import case", exact=True).click()
                page.get_by_role("link", name="Back to All cases").click()
                expect(search).to_have_value("North")
                expect(page.get_by_role("link", name="North warehouse")).to_be_visible()
                expect(excluded_case).to_have_count(0)
