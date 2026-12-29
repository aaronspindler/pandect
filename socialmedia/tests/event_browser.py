"""Keyboard access to original organizer excerpts and capture dates."""

from datetime import timedelta
from itertools import product
from urllib.parse import urlsplit

from playwright.sync_api import expect

from config.tests.browser_base import CaseBrowserTestCase
from core.analysis.worker import process_run
from socialmedia.tests.test_event_notices import PUBLISHED, keep, notice, revision


class EventNoticeBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "event-notices"

    def test_compare_and_return_from_each_type_of_citation(self):
        keep(self.case, self.owner, "Printed program", notice())
        keep(
            self.case,
            self.owner,
            "Venue update",
            revision(),
            PUBLISHED + timedelta(days=1),
        )
        self.make_text_record()
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                contacts = []

                def block(route, contacts=contacts):
                    contacts.append(route.request.url)
                    route.abort()

                page.route("https://**/*", block)
                capture = engine if javascript else f"{engine}-no-js"
                page.goto(chooser)
                page.get_by_role(
                    "link", name="Compare event notices", exact=True
                ).press("Enter")
                expect(
                    page.get_by_role("checkbox", name="Interview notes")
                ).to_have_count(0)
                for title in ("Printed program", "Venue update"):
                    choice = page.get_by_role("checkbox", name=title)
                    choice.press("Space")
                    expect(choice).to_be_checked()
                self.capture(page, capture, "selection")
                page.get_by_role("button", name="Start analysis").press("Enter")
                expect(
                    page.get_by_role("button", name="Cancel processing")
                ).to_be_visible()
                self.db(process_run, urlsplit(page.url).path.rstrip("/").split("/")[-1])
                if not javascript:
                    page.get_by_role("link", name="Refresh status").press("Enter")
                venue = page.get_by_role("article", name="Venue", exact=True)
                expect(venue).to_be_visible(timeout=15000)
                expect(venue).to_contain_text("Assembly hall")
                expect(venue).to_contain_text("Pier 4")
                self.assert_viewport_reflow(page, capture, "comparison")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, capture, "comparison-dark")
                page.emulate_media(forced_colors="active")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "comparison-zoom")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(forced_colors="none")
                page.evaluate("document.documentElement.style.fontSize = ''")
                venue.get_by_role("link", name="Venue update").press("Enter")
                expect(page.locator("#cited-passage")).to_have_text('"Assembly hall"')
                self.capture(page, capture, "exact-field")
                page.get_by_role("link", name="Back to comparison").press("Enter")
                expect(
                    venue.get_by_role("link", name="Venue", exact=True)
                ).to_be_focused()
                dates = page.get_by_role("article", name="Publication", exact=True)
                dates.get_by_role("link", name="Printed program").press("Enter")
                expect(page.locator("#capture-published")).to_be_in_viewport()
                self.capture(page, capture, "publication")
                self.assertEqual(contacts, [])
