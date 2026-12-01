"""Walk a private case package through native pages without JavaScript."""

import re
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryFile
from unittest import skipUnless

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
                expect(page.get_by_role("heading", name="Case Tools")).to_be_visible()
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
