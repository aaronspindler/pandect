"""Follow a transaction to its recorded clocks and back by keyboard."""

import json
import re
from itertools import product

from playwright.sync_api import expect

from config.tests.browser_base import CaseBrowserTestCase
from core.evidence.tests.test_time_comparison import example
from people.models import Person
from vehicle.models import Vehicle


class ComparisonBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "time-comparisons"

    def test_review_and_return_to_unsequenced_line(self):
        vehicle = Vehicle.objects.create(case=self.case, model="Van 7")
        person = Person.objects.create(case=self.case, first_name="Dispatch")
        example(self.case, vehicle, person)
        url = self.url("core:evidence:chronology", case_id=self.case.pk)
        for engine, script in product(self.engines, (False, True)):
            with (
                self.subTest(engine=engine, script=script),
                self.browser_page(
                    engine, java_script_enabled=script, timezone_id="UTC"
                ) as (_, page),
            ):
                self.authenticate(page)
                page.goto(url + "?view=day&day=2026-12-13")
                page.get_by_role("link", name="Compare times", exact=True).press(
                    "Enter"
                )
                page.get_by_role("link", name="Browse document checks").press("Enter")
                page.locator("#processing-check-history").get_by_role(
                    "link", name=re.compile("Extract document text")
                ).press("Enter")
                page.get_by_role("link", name="Review 2 statement rows").first.press(
                    "Enter"
                )
                page.get_by_role(
                    "link", name="Compare times for line 1", exact=True
                ).press("Enter")
                expect(
                    page.get_by_role("checkbox", name=re.compile("Purchase"))
                ).to_be_checked()
                page.get_by_role("checkbox", name=re.compile("Refund")).press("Space")
                page.get_by_label("Comparison window in minutes").fill("5")
                if not script:
                    self.assert_viewport_reflow(page, engine, "choices")
                page.get_by_role("button", name="Choose a call").press("Enter")
                page.get_by_role("link", name=re.compile("Gate call")).press("Enter")
                page.get_by_role("link", name=re.compile("Van sample 1")).press("Enter")
                expect(page.get_by_text("5 minutes apart")).to_be_visible()
                page.get_by_role("button", name="Save comparison").press("Enter")
                expect(
                    page.get_by_role("heading", name="Time comparison", exact=True)
                ).to_be_visible()
                if script:
                    self.assert_viewport_reflow(page, engine, "saved")
                    page.evaluate("document.documentElement.style.fontSize = '200%'")
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 321
                    )
                    self.capture(page, engine, "large-text")
                    page.evaluate("document.documentElement.style.fontSize = ''")
                    page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                    self.capture(page, engine, "dark")
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "forced")
                    page.emulate_media(forced_colors="none")
                selected = page.locator('[aria-current="step"]')
                for index, label in enumerate(("Van sample 1", "line 1", "line 4"), 2):
                    page.get_by_role("link", name="Next source").press("Enter")
                    expect(page.locator("#review-position")).to_contain_text(
                        f"{index} of 4"
                    )
                    expect(selected).to_contain_text(label)
                page.get_by_role("link", name="Open selected source").press("Enter")
                expect(page.get_by_text("Marked on page 2 · 4")).to_be_visible()
                expect(page.locator("#document-preview img")).to_have_js_property(
                    "naturalWidth", 1360
                )
                expect(page.locator("#document-preview rect")).to_be_in_viewport()
                self.capture(page, engine, "cell" if script else "no-js-cell")
                page.get_by_role("link", name="Back to time comparison").first.press(
                    "Enter"
                )
                expect(page.locator("#comparison-source-4")).to_be_focused()
                expect(selected).to_contain_text("Refund")
                self.capture(page, engine, "return" if script else "no-js-return")
                page.get_by_role("link", name="Previous source").press("Enter")
                expect(selected).to_contain_text("Purchase")
                with page.expect_download() as download:
                    page.get_by_role("link", name="Download comparison").press("Enter")
                data = json.loads(download.value.path().read_bytes())
                self.assertEqual(data["comparison"]["elapsed_seconds"], 300)
