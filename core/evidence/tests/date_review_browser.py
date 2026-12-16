"""Compare a corrected event date with keyboard-only local navigation."""

import re

from django.core.files.uploadedfile import SimpleUploadedFile
from playwright.sync_api import expect

from cases.models import CaseMembership
from config.tests.browser_base import CaseBrowserTestCase
from core.evidence.tests.test_date_review import EMAIL, extract
from document.models import DocumentEvidence
from text.models import TextEvidence


class DateReviewBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "event-dates"

    def layouts(self, page, engine):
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
            self.capture(page, engine, f"compare-{width}-{height}")
            if width == 390:
                page.locator("#possible-dates").evaluate(
                    "element => element.scrollIntoView()"
                )
                self.capture(page, engine, "mobile-readings")
                page.evaluate("window.scrollTo(0, 0)")
        page.evaluate("document.documentElement.style.fontSize = '200%'")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 321)
        self.capture(page, engine, "large-text")
        page.evaluate("document.documentElement.style.fontSize = ''")
        page.set_viewport_size({"width": 1440, "height": 900})
        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
        self.capture(page, engine, "dark")
        page.emulate_media(color_scheme="light", forced_colors="active")
        self.capture(page, engine, "forced")
        page.emulate_media(forced_colors="none")

    def follow_review_links(self, page, engine):
        page.get_by_role("link", name="Compare another").press("Enter")
        expect(page.locator("#corrections")).to_be_focused()
        page.get_by_role("link", name="Compare Later dispatch").press("Enter")
        saved = page.get_by_role("link", name="Saved correction")
        back = page.get_by_role("link", name="Back to possible dates")
        saved.press("Enter")
        page.wait_for_url("**#finding-*")
        expect(page.locator(".analysis-finding:target")).to_be_focused()
        back.press("Enter")
        expect(saved).to_be_focused()
        page.locator("#date-history summary").press("Enter")
        earlier = page.locator("#date-history a.record-link").last
        earlier.press("Enter")
        page.wait_for_url("**#finding-*")
        expect(page.locator(".analysis-finding:target")).to_be_focused()
        back.press("Enter")
        expect(earlier).to_be_focused()
        expect(page.locator("#date-history")).to_have_js_property("open", True)
        self.assertIn("reviews=1", page.url)
        self.assertIn("type=document", page.url)
        expect(
            page.get_by_role("link", name="Later dispatch", exact=True)
        ).to_be_visible()
        self.capture(page, engine, f"history-return-{page.viewport_size['width']}")

    def test_compare_save_and_return_to_filtered_occurrence(self):
        viewer = self.make_user("date-viewer")
        CaseMembership.objects.create(case=self.case, user=viewer, role="viewer")
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Dispatch update",
            body="Correction: the pickup is 2026-06-17.",
        )
        extract(self.case, "text", note)
        alternative = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Later dispatch",
            body="Correction: the pickup is 2026-06-18.",
        )
        extract(self.case, "text", alternative)
        mail = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Pickup email",
            file=SimpleUploadedFile("pickup.eml", EMAIL),
        )
        extract(self.case, "document", mail)
        start = (
            self.url("core:evidence:chronology", case_id=self.case.pk)
            + "?view=unplaced&type=document"
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(
                    engine, java_script_enabled=False, timezone_id="America/Toronto"
                ) as (_, page),
            ):
                self.authenticate(page)
                page.goto(start)
                link = page.get_by_role("link", name="Review possible dates")
                link.press("Enter")
                expect(
                    page.get_by_role("heading", name="Possible event dates")
                ).to_be_visible()
                page.get_by_role(
                    "link",
                    name=re.compile("Compare a dated correction|Compare another"),
                ).press("Enter")
                expect(page.locator("#corrections")).to_be_focused()
                page.get_by_role("link", name="Compare Dispatch update").press("Enter")
                expect(
                    page.get_by_role("heading", name="Correction to compare")
                ).to_be_visible()
                save = page.get_by_role("button", name="Save decision")
                if engine == self.engines[0]:
                    self.layouts(page, engine)
                else:
                    self.capture(page, engine, "comparison")
                save.press("Enter")
                expect(page.get_by_role("alert")).to_contain_text(
                    "This field is required"
                )
                correction = page.get_by_role(
                    "radio", name=re.compile("Dated correction")
                )
                correction.press("Space")
                expect(correction).to_be_checked()
                save.press("Enter")
                expect(page.get_by_text("Date accepted.", exact=True)).to_be_visible()
                expect(
                    page.get_by_text(re.compile("^Accepted · 2026-06-17"))
                ).to_be_visible()
                original = page.get_by_role("link", name="Dispatch update", exact=True)
                original.press("Enter")
                # The reader's Back link can render before native fragment focus.
                page.wait_for_url("**#cited-passage")
                expect(page.locator("#cited-passage")).to_be_focused()
                page.get_by_role("link", name="Back to possible dates").press("Enter")
                expect(original).to_be_focused()
                correction.press("Space")
                save.press("Enter")
                expect(page.get_by_text("Date accepted.", exact=True)).to_be_visible()
                self.follow_review_links(page, engine)
                page.get_by_role("link", name="Back to chronology").press("Enter")
                expect(link).to_be_focused()
                self.assertIn("type=document", page.url)
            with (
                self.subTest(engine=engine, role="viewer"),
                self.browser_page(engine) as (_, page),
            ):
                self.authenticate(page, viewer)
                page.goto(start)
                page.get_by_role("link", name="Review possible dates").press("Enter")
                expect(
                    page.get_by_text("Viewers can inspect", exact=False)
                ).to_be_visible()
                expect(page.get_by_role("radio")).to_have_count(0)
                expect(page.get_by_role("button", name="Save decision")).to_have_count(
                    0
                )
                page.set_viewport_size({"width": 390, "height": 844})
                self.capture(page, engine, "viewer")
                self.follow_review_links(page, engine)
