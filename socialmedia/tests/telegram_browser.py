"""Follow a Telegram source from private evidence to a review and back."""

from urllib.parse import urlsplit

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from playwright.sync_api import expect

from cases.models import CaseMembership
from config.tests.browser_base import CaseBrowserTestCase
from document.models import DocumentEvidence
from people.models import Person
from socialmedia.models import PublicCapture, TelegramReview
from socialmedia.tests.telegram_fixtures import ORIGIN, changed, export, notice


@override_settings(PANDECT_AIRGAP=True)
class TelegramBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "telegram"

    def setUp(self):
        super().setUp()
        self.person = Person.objects.create(case=self.case, first_name="Rowan")
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        self.first = self.document(
            "Morning notice",
            export(
                notice(),
                notice(18, "The south gate is closed."),
                notice(19, "Arrive early."),
                notice(20, "Check in at the booth."),
                notice(27, "Parking on Wharf Road."),
            ),
        )
        self.second = self.document(
            "Revised notice",
            export(
                changed(),
                notice(18, "The south gate is closed."),
                notice(20, "Check in at the booth."),
                notice(
                    22, "Harbour map", photo="https://example.invalid/private-pixel.png"
                ),
                name="Quay updates",
            ),
            "https://t.me/FictionalNotices",
        )

    def document(self, title, raw, url=ORIGIN):
        item = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title=title,
            file=SimpleUploadedFile(
                "result.json", raw, content_type="application/json"
            ),
        )
        PublicCapture.objects.create(
            case=self.case, document=item, source_url=url, collected_at=timezone.now()
        )
        return item

    def enter(self, page):
        page.goto(
            self.url(
                "core:evidence:detail",
                case_id=self.case.pk,
                kind="document",
                evidence_id=self.first.pk,
            )
        )
        self.open_evidence_panel(page, "info").get_by_role(
            "link", name="Review Telegram channel"
        ).press("Enter")
        expect(page.get_by_role("heading", name="Ferry notices")).to_be_visible()

    def test_compare_and_check_source_without_leaving_pandect(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (ctx, page):
                blocked = []

                def local(route, blocked=blocked):
                    if (
                        urlsplit(route.request.url).netloc
                        != urlsplit(self.live_server_url).netloc
                    ):
                        blocked.append(route.request.resource_type)
                        route.abort()
                    else:
                        route.continue_()

                ctx.route("**/*", local)
                self.authenticate(page)
                self.enter(page)
                page.get_by_label("Compare with").select_option(str(self.second.pk))
                page.get_by_role("button", name="Compare posts").press("Enter")
                expect(
                    page.get_by_role("heading", name="Compared with Quay updates")
                ).to_be_visible()
                expect(page.locator("#entry-1")).to_contain_text("Different")
                expect(page.locator("#entry-2")).to_contain_text("Same")
                expect(page.locator("#entry-3")).to_contain_text("Only in this file")
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme)
                    self.assert_viewport_reflow(page, engine, "compare-" + theme)
                page.get_by_role("link", name="Other entry 1", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Telegram post 21")
                ).to_be_visible()
                expect(
                    page.get_by_text("Now Pier 4 at noon.", exact=True)
                ).to_be_visible()
                self.capture(page, engine, "summary-narrow")
                page.set_viewport_size({"width": 1440, "height": 900})
                self.capture(page, engine, "summary")
                page.locator("summary", has_text="Original JSON").press("Enter")
                expect(page.locator("pre")).to_contain_text(
                    '"forwarded_from": "Day shift"'
                )
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme)
                    self.assert_viewport_reflow(page, engine, "post-" + theme)
                page.get_by_role("link", name="Back to channel").press("Enter")
                expect(
                    page.get_by_role("heading", name="Compared with Ferry notices")
                ).to_be_visible()
                page.get_by_role("link", name="Post 22 · Entry 4").press("Enter")
                expect(
                    page.get_by_text(
                        "https://example.invalid/private-pixel.png", exact=True
                    )
                ).to_be_visible()
                expect(
                    page.locator(
                        'a[href*="example.invalid"],img[src*="example.invalid"]'
                    )
                ).to_have_count(0)
                self.assertEqual(blocked, [])

    def test_review_correction_and_read_only_without_scripts(self):
        viewer = self.make_user("review-reader")
        editor = self.make_user("review-editor")
        for role, user in (("editor", editor), ("viewer", viewer)):
            CaseMembership.objects.create(case=self.case, user=user, role=role)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page, editor)
                self.enter(page)
                page.get_by_role("link", name="Post 21 · Entry 1").press("Enter")
                page.locator("summary", has_text="Original JSON").press("Enter")
                expect(page.locator("pre")).to_contain_text('"id": 21')
                page.get_by_label("Related person").select_option(str(self.person.pk))
                page.get_by_label("Reason for this decision").fill(
                    "The meeting notice mentions this person."
                )
                page.get_by_label("I checked").check()
                page.get_by_role("button", name="Save decision").press("Enter")
                expect(
                    page.get_by_role("heading", name="Decision history")
                ).to_be_visible()
                expect(page.get_by_role("link", name="Rowan").first).to_be_visible()
                page.get_by_label("Reason for this decision").fill(
                    "Correction after a duplicate name."
                )
                page.get_by_label("I checked").check()
                page.get_by_role("button", name="Save decision").press("Enter")
                expect(
                    page.get_by_text(
                        "Correction after a duplicate name.", exact=True
                    ).first
                ).to_be_visible()
                address = page.url
            with self.browser_page(engine) as (_, page):
                self.authenticate(page, viewer)
                page.goto(address)
                expect(page.get_by_role("button", name="Save decision")).to_have_count(
                    0
                )
                page.get_by_role("link", name="Rowan").first.click()
                expect(
                    page.get_by_role("heading", name="Telegram post decisions")
                ).to_be_visible()
                expect(
                    page.get_by_text("Earlier link", exact=False).first
                ).to_be_visible()
        self.assertEqual(TelegramReview.objects.count(), 2 * len(self.engines))

    def test_reject_account_data_and_resume_retained_channel(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(self.url("core:evidence:create", case_id=self.case.pk))
                control = page.locator("summary", has_text="Import records")
                target = page.get_by_role("link", name="Telegram channel export")
                if not target.is_visible():
                    control.press("Enter")
                target.press("Enter")
                expect(
                    page.get_by_role("heading", name="Import Telegram channel")
                ).to_be_visible()
                page.get_by_label("Title", exact=True).fill("Harbour news")
                page.get_by_label("Source URL", exact=True).fill(ORIGIN)
                page.locator("#id_collected_at").fill("2026-01-05T10:00")
                page.get_by_label("I checked that").check()
                file = page.get_by_label("Original file")
                select = {"name": "result.json", "mimeType": "application/json"}
                file.set_input_files(
                    select | {"buffer": export(notice(), type="private_channel")}
                )
                save = page.get_by_role("button", name="Retain and review")
                save.press("Enter")
                expect(page.locator("[data-error-summary]")).to_be_focused()
                expect(page.locator("[data-error-summary]")).to_contain_text(
                    "public channel"
                )
                expect(page.get_by_label("Title", exact=True)).to_have_value(
                    "Harbour news"
                )
                self.capture(page, engine, "invalid")
                file.set_input_files(
                    select | {"buffer": export(notice(89, engine), name="Harbour news")}
                )
                page.get_by_label("I checked that").check()
                save.press("Enter")
                expect(
                    page.get_by_role("heading", name="Harbour news", exact=True)
                ).to_be_visible()
                page.reload()
                page.get_by_role("link", name="Post 89 · Entry 1").press("Enter")
                expect(
                    page.get_by_role("heading", name="Telegram post 89")
                ).to_be_visible()
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(
                    page.get_by_role("heading", name="Harbour news", exact=True)
                ).to_be_visible()
        self.assertFalse(TelegramReview.objects.exists())
