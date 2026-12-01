"""Public marketing journeys and progressive enhancement."""

import os
import sys
from itertools import pairwise
from urllib.parse import unquote, urlsplit

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from config.tests.browser_artifacts import artifact_directory
from core.evidence.types import KINDS
from marketing.catalogue import ANALYSES, IMPORTS, REPORTS
from marketing.safety_notice import safety_notice_pdf
from marketing.tests.test_views import (
    INVESTIGATION_GUIDES,
    PRACTICAL_PAGES,
    PUBLIC_PAGES,
)

VIEWPORTS = ((1440, 900), (1440, 1024), (768, 1024), (390, 844), (360, 900), (320, 844))
HOME_EXAMPLES = (
    ("conversations", "Conversations", "conversation-comparison"),
    ("vehicle-locations", "Vehicle locations", "trip-map"),
    ("documents", "Documents", "invitation-reader"),
)


class MarketingBrowserTests(StaticLiveServerTestCase):
    def goto(self, page, path):
        response = page.goto(self.live_server_url + path)
        if response is None:
            expect(page).to_have_url(self.live_server_url + path)
        else:
            self.assertEqual(response.status, 200, path)

    def assert_reflow(self, page):
        self.assertTrue(
            page.evaluate(
                "document.documentElement.scrollWidth <= window.innerWidth + 1"
            ),
            f"Horizontal overflow at {page.viewport_size}: {page.url}",
        )

    def assert_control_sizes(self, page):
        undersized = page.locator(
            ".marketing-header a, footer a, main nav a, summary, "
            ".textlink, .inspect-figure"
        ).evaluate_all(
            """elements => elements.flatMap(el => {
                const box = el.getBoundingClientRect();
                return box.width && (box.width < 44 || box.height < 44)
                    ? [el.textContent.trim()] : [];
            })"""
        )
        self.assertEqual(undersized, [], f"Small controls on {page.url}")

    def check_local_links(self, page, links):
        for href in sorted(links):
            target = urlsplit(href)
            response = page.context.request.get(self.live_server_url + href)
            self.assertLess(response.status, 400, href)
            if target.fragment and "text/html" in response.headers.get(
                "content-type", ""
            ):
                page.goto(self.live_server_url + href)
                self.assertTrue(
                    page.evaluate(
                        "id => !!document.getElementById(id)", unquote(target.fragment)
                    ),
                    href,
                )

    def check_layouts(self, page, engine, artifacts):
        links = set()
        guide_excerpts = set()
        routes = {
            **PUBLIC_PAGES,
            "home-vehicle-locations": "/?example=vehicle-locations",
            "home-documents": "/?example=documents",
            "features-communications": "/evidence/?type=communications",
        }
        for name, path in routes.items():
            self.goto(page, path)
            expect(page.get_by_role("heading", level=1)).to_have_count(1)
            if name in INVESTIGATION_GUIDES:
                records = page.locator("main article section#records")
                expect(records).to_be_visible()
                expect(page.locator("main article > header")).to_contain_text(
                    "· Fictional case"
                )
                citations = records.locator("dt").all_inner_texts()
                excerpts = records.locator("dd").all_inner_texts()
                self.assertGreaterEqual(len(excerpts), 2)
                self.assertLessEqual(len(excerpts), 4)
                self.assertEqual(len(citations), len(excerpts))
                self.assertTrue(all(text.strip() for text in (*citations, *excerpts)))
                self.assertFalse(guide_excerpts.intersection(excerpts), path)
                guide_excerpts.update(excerpts)
            expect(
                page.get_by_role("link", name="Open source on GitHub")
            ).to_have_attribute("href", "https://github.com/aaronspindler/pandect")
            self.assertTrue(
                page.locator('a[href^="#"]').evaluate_all(
                    "links => links.every(link => "
                    "document.getElementById(link.hash.slice(1)))"
                ),
                path,
            )
            links.update(
                page.locator('a[href^="/"]').evaluate_all(
                    "links => links.map(link => link.getAttribute('href'))"
                )
            )
            if name == "investigations":
                for slug, route in PUBLIC_PAGES.items():
                    if slug.startswith("investigation_"):
                        expect(page.locator(f'main a[href="{route}"]')).to_be_visible()
            for width, height in VIEWPORTS:
                page.set_viewport_size({"width": width, "height": height})
                self.assert_reflow(page)
                self.assert_control_sizes(page)
                if name == "evidence":
                    self.assertTrue(
                        page.locator(".catalogue-method > h3").evaluate_all(
                            "titles => titles.every(el => "
                            "el.getBoundingClientRect().height > 0)"
                        )
                    )
                page.screenshot(
                    path=artifacts / f"{engine}-{name}-{width}x{height}.png",
                    full_page=name not in ("evidence", "features-communications"),
                )
            page.locator("html").evaluate("el => el.style.fontSize = '200%'")
            self.assert_reflow(page)
            page.screenshot(path=artifacts / f"{engine}-{name}-text-200.png")
            page.locator("html").evaluate("el => el.style.removeProperty('font-size')")
            if name == "evidence":
                # Space available at 400% zoom on a 1440 × 900 display.
                page.set_viewport_size({"width": 360, "height": 225})
                self.assert_reflow(page)
                self.assert_control_sizes(page)
        self.check_local_links(page, links)

        for appearance in ("dark", "reduced-motion", "forced-colors"):
            if appearance == "forced-colors" and engine != "chromium":
                continue
            page.emulate_media(
                color_scheme="dark" if appearance == "dark" else "light",
                reduced_motion="reduce"
                if appearance == "reduced-motion"
                else "no-preference",
                forced_colors="active" if appearance == "forced-colors" else "none",
            )
            appearance_pages = (
                {"home": "/", "evidence": "/evidence/"}
                if appearance == "reduced-motion"
                else routes
            )
            for name, path in appearance_pages.items():
                self.goto(page, path)
                self.assert_reflow(page)
                if appearance == "forced-colors":
                    expect(page.locator("header .wordmark-fallback")).to_be_visible()
                page.screenshot(path=artifacts / f"{engine}-{name}-{appearance}.png")
        page.emulate_media(
            color_scheme="light", reduced_motion="no-preference", forced_colors="none"
        )

    def check_navigation(self, page, engine):
        page.set_viewport_size({"width": 390, "height": 844})
        self.goto(page, "/")
        header_positions = (
            page.get_by_role("banner")
            .get_by_role("link")
            .evaluate_all(
                """links => links.map(link => {
                const box = link.getBoundingClientRect();
                return {x: box.x, y: box.y + box.height / 2}; })"""
            )
        )
        for previous, current in pairwise(header_positions):
            self.assertGreaterEqual(current["y"], previous["y"] - 1)
            if abs(current["y"] - previous["y"]) < 1:
                self.assertGreater(current["x"], previous["x"])
        tab_key = (
            "Alt+Tab" if engine == "webkit" and sys.platform == "darwin" else "Tab"
        )
        page.keyboard.press(tab_key)
        expect(page.get_by_role("link", name="Skip to content")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator("#main-content")).to_be_focused()

        for scope, label, target in (
            ("banner", "Features", "/evidence/"),
            ("banner", "Examples", "/investigations/"),
            ("banner", "Sign in", reverse("account_login")),
            ("contentinfo", "Roadmap", "/roadmap/"),
            ("contentinfo", "Trust", "/trust/"),
            ("main", "Follow the conversation", "/investigations/communications/"),
            ("main", "Who can see what I add?", "/trust/#access"),
        ):
            self.goto(page, "/")
            link = page.get_by_role(scope).get_by_role("link", name=label, exact=True)
            for _ in range(page.get_by_role("link").count() + 1):
                page.keyboard.press(tab_key)
                if link.evaluate("el => el === document.activeElement"):
                    break
            expect(link).to_be_focused()
            self.assertEqual(
                link.evaluate("el => getComputedStyle(el).outlineWidth"), "3px"
            )
            page.keyboard.press("Enter")
            expect(page).to_have_url(self.live_server_url + target)
            if "#" in target:
                expect(page.locator(":target")).to_be_in_viewport()

        for fragment in (
            "available",
            "analysis",
            "configured-services",
            "limits",
            "self-hosting",
        ):
            self.goto(page, "/product/#" + fragment)
            expect(page).to_have_url(self.live_server_url + "/#" + fragment)
            target = page.locator(":target")
            expect(target).to_be_in_viewport()
            if fragment in ("configured-services", "limits"):
                for href in ("/evidence/#requirements", "/trust/#processing"):
                    expect(target.locator(f'a[href="{href}"]')).to_be_in_viewport()
        self.goto(page, "/investigations/")
        path = reverse("marketing:investigation_osint")
        page.locator(f'main a[href="{path}"]').press("Enter")
        expect(page).to_have_url(self.live_server_url + path)
        page.get_by_role("link", name="All examples").press("Enter")
        expect(page).to_have_url(self.live_server_url + "/investigations/")

    def check_guide_navigation(self, page, engine, artifacts):
        page.set_viewport_size({"width": 320, "height": 844})
        self.goto(page, "/")
        footer = page.get_by_role("navigation", name="Footer navigation")
        for path in (*PRACTICAL_PAGES.values(), *INVESTIGATION_GUIDES.values()):
            link = footer.locator(f'a[href="{path}"]')
            expect(link).to_be_visible()
            self.assertTrue(link.inner_text().strip())
        boxes = footer.get_by_role("link").evaluate_all(
            "links => links.map(link => link.getBoundingClientRect().toJSON())"
        )
        for index, box in enumerate(boxes):
            self.assertGreaterEqual(box["left"], 0)
            self.assertLessEqual(box["right"], 320)
            for other in boxes[index + 1 :]:
                self.assertFalse(
                    box["left"] < other["right"]
                    and other["left"] < box["right"]
                    and box["top"] < other["bottom"]
                    and other["top"] < box["bottom"],
                    "Footer links overlap on a narrow screen",
                )
        footer.screenshot(path=artifacts / f"{engine}-footer-320.png")
        path = INVESTIGATION_GUIDES["guide_property_claims"]
        footer.locator(f'a[href="{path}"]').press("Enter")
        expect(page).to_have_url(self.live_server_url + path)
        expect(page.locator("#records")).to_be_visible()

        for start, guide in (
            ("investigation_communications", "first_case"),
            ("investigation_vehicle_location", "first_case"),
            ("trust", "share_records"),
            ("evidence", "share_records"),
        ):
            self.goto(page, PUBLIC_PAGES[start])
            content = page.get_by_role("main")
            if start == "evidence":
                content = content.locator(".catalogue-workspace-row").filter(
                    has=page.get_by_role("heading", name="Prepare a copy to share")
                )
            destination = PRACTICAL_PAGES[guide]
            content.locator(f'a[href="{destination}"]').press("Enter")
            expect(page).to_have_url(self.live_server_url + destination)
            expect(page.get_by_role("heading", level=1)).to_be_visible()

    def check_examples(self, page):
        self.goto(page, "/")
        for example, label, anchor in HOME_EXAMPLES:
            tab = page.get_by_role("main").get_by_role("link", name=label, exact=True)
            tab.press("Enter")
            expect(page.locator(f"#{example}")).to_be_visible()
            expect(tab).to_have_attribute("aria-current", "true")
            section = page.locator(f"#{example}")
            disclosure = section.locator("details").first
            disclosure.locator("summary").press("Enter")
            expect(disclosure).to_have_attribute("open", "")
            figure = section.locator(f'[id$="{anchor}"]')
            self.check_full_size(page, figure)
        original = page.get_by_role(
            "link", name="Open the original safety hold notice (PDF)"
        )
        expect(original).to_have_attribute(
            "href", reverse("marketing:safety_notice") + "#page=2"
        )
        download = page.get_by_role(
            "link", name="Download the three-page safety hold notice"
        )
        with page.expect_download() as result:
            download.click()
        notice = result.value
        # WebKit can replace spaces in the filesystem suggestion with underscores.
        self.assertIn(
            notice.suggested_filename,
            ("Safety hold notice.pdf", "Safety_hold_notice.pdf"),
        )
        self.assertEqual(notice.path().read_bytes(), safety_notice_pdf())

        for path, figure_id, source_id in (
            ("/investigations/incidents/", "chronology-day", "chronology-source"),
            ("/evidence/?type=communications", "case-chat-example", "case-chat-source"),
        ):
            self.goto(page, path)
            figure = page.locator("#" + figure_id)
            self.check_full_size(page, figure)
            source = figure.locator("details").filter(has=page.locator("#" + source_id))
            source.locator("summary").press("Enter")
            expect(source).to_have_attribute("open", "")
            self.check_full_size(page, source.locator("#" + source_id))
            source.locator("summary").press("Enter")
            expect(source).not_to_have_attribute("open", "")
        self.goto(page, "/investigations/communications/#screenshot-overlap")
        expect(page.locator(":target")).to_be_in_viewport()
        self.check_full_size(page, page.locator("#screenshot-overlap"))

    def check_full_size(self, page, figure):
        image = figure.locator("img").first
        expect(image).to_be_visible()
        self.assertTrue(image.get_attribute("alt").strip())
        image.scroll_into_view_if_needed()
        self.assertTrue(
            image.evaluate("img => img.decode().then(() => img.naturalWidth > 0)")
        )
        link = figure.get_by_role("link", name="View full size", exact=False).first
        expect(link).to_be_visible()
        href = link.get_attribute("href")
        self.assertEqual(href, image.get_attribute("src"))
        response = page.context.request.get(self.live_server_url + href)
        self.assertEqual(response.status, 200)
        self.assertTrue(response.headers["content-type"].startswith("image/"))

    def check_catalogue(self, page):
        self.goto(page, "/evidence/")
        self.assertCountEqual(
            page.locator(".catalogue-profile").evaluate_all(
                "items => items.map(el => el.id)"
            ),
            KINDS,
        )
        self.assertCountEqual(
            page.locator(".catalogue-method").evaluate_all(
                "items => items.map(el => el.id)"
            ),
            [
                f"{group}-{key}"
                for group, rows in (
                    ("analysis", ANALYSES),
                    ("reports", REPORTS),
                    ("imports", IMPORTS),
                )
                for key in rows
            ],
        )
        families = page.get_by_role(
            "navigation", name="What kind of record do you have?"
        )
        expect(families.locator("[aria-current]")).to_have_text("All tools")
        for kind in KINDS:
            self.goto(page, "/evidence/#" + kind)
            profile = page.locator("#" + kind)
            expect(profile).to_be_in_viewport()
            summary = profile.locator("summary")
            summary.press("Enter")
            expect(profile).to_have_attribute("open", "")
            summary.press("Enter")
            expect(profile).not_to_have_attribute("open", "")

        families.get_by_role("link", name="Messages & calls").press("Enter")
        expect(families.locator("[aria-current]")).to_have_text("Messages & calls")
        expect(page.locator("#analysis-colocation")).to_have_count(0)
        expect(page.locator(".catalogue-profile")).to_have_count(3)
        expect(page.locator("#reports-calls")).to_be_visible()
        expect(page.locator("#imports-imessage_import")).to_be_visible()
        method = page.locator("#analysis-session_summaries")
        expect(method).to_contain_text("Requires AI setup")
        details = method.locator("details")
        summary = details.locator("summary")
        expect(details).not_to_have_attribute("open", "")
        summary.press("Enter")
        expect(details).to_have_attribute("open", "")
        expect(details).to_contain_text(ANALYSES["session_summaries"]["setup"])
        self.assertEqual(
            summary.evaluate("el => getComputedStyle(el).outlineWidth"), "3px"
        )
        for width, height in VIEWPORTS:
            page.set_viewport_size({"width": width, "height": height})
            self.assert_reflow(page)
            self.assert_control_sizes(page)
        details.get_by_role("link", name="Text message", exact=True).press("Enter")
        expect(page.locator("#text-message:target")).to_be_in_viewport()
        page.go_back()
        expect(page).to_have_url(
            self.live_server_url + "/evidence/?type=communications"
        )
        page.get_by_role("link", name="See a Case Chat answer and its sources").press(
            "Enter"
        )
        expect(page.locator("#case-chat-example:target")).to_be_in_viewport()
        expect(families.locator("[aria-current]")).to_have_text("Messages & calls")
        page.go_back()
        expect(page).to_have_url(
            self.live_server_url + "/evidence/?type=communications"
        )
        families.get_by_role("link", name="Images", exact=True).press("Enter")
        expect(page.locator("#analysis-plate_ocr")).to_be_visible()
        expect(method).to_have_count(0)
        page.go_back()
        expect(families.locator("[aria-current]")).to_have_text("Messages & calls")
        self.goto(page, "/evidence/?type=unknown")
        expect(families.locator("[aria-current]")).to_have_text("All tools")
        expect(page.locator(".catalogue-profile")).to_have_count(len(KINDS))
        families.get_by_role("link", name="All tools").press("Enter")
        expect(page).to_have_url(self.live_server_url + "/evidence/")

    def check_enhanced_viewer(self, page):
        self.goto(page, "/evidence/?type=communications#case-chat-example")
        source = page.locator("#case-chat-example details")
        source.locator("summary").press("Enter")
        opener = source.get_by_role("link", name="View full size", exact=False)
        source_image = self.live_server_url + opener.get_attribute("href")
        expect(opener).to_have_attribute("aria-haspopup", "dialog")
        opener.press("Enter")
        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role("button", name="Close")).to_be_focused()
        self.assertEqual(page.reload().status, 200)
        expect(dialog.get_by_role("img")).to_have_attribute("src", source_image)
        page.go_back()
        expect(dialog).not_to_be_visible()
        expect(source).to_have_attribute("open", "")
        expect(opener).to_be_focused()
        page.go_forward()
        expect(dialog.get_by_role("img")).to_have_attribute("src", source_image)
        page.keyboard.press("Escape")
        expect(dialog).not_to_be_visible()
        expect(source).to_have_attribute("open", "")
        expect(opener).to_be_focused()

    def test_public_pages_and_optional_image_viewer(self):
        engines = tuple(
            name.strip()
            for name in os.environ.get(
                "PANDECT_BROWSER_ENGINES", "chromium,webkit"
            ).split(",")
            if name.strip()
        )
        self.assertTrue(engines and not set(engines) - {"chromium", "webkit"})
        artifacts = artifact_directory("marketing-browser")
        with sync_playwright() as playwright:
            for engine in engines:
                with self.subTest(engine=engine):
                    browser = getattr(playwright, engine).launch()
                    try:
                        page = browser.new_page(
                            java_script_enabled=False, color_scheme="light"
                        )
                        with self.subTest(journey="layouts"):
                            self.check_layouts(page, engine, artifacts)
                        with self.subTest(journey="navigation"):
                            self.check_navigation(page, engine)
                        with self.subTest(journey="guides"):
                            self.check_guide_navigation(page, engine, artifacts)
                        with self.subTest(journey="examples"):
                            self.check_examples(page)
                        with self.subTest(journey="catalogue"):
                            self.check_catalogue(page)
                        page.close()
                        enhanced = browser.new_page(
                            viewport={"width": 320, "height": 844}
                        )
                        self.check_enhanced_viewer(enhanced)
                    finally:
                        browser.close()
