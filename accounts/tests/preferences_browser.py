"""Explicit Playwright journeys for account preferences."""

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from django.urls import reverse
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import CaseBrowserTestCase
from document.models import DocumentEvidence


class AccountPreferencesBrowserTests(CaseBrowserTestCase):
    def test_device_timezone_and_account_override(self):
        item = self.make_text_record("Source 01")
        item.collected_at = datetime(2026, 7, 1, 0, 30, tzinfo=UTC)
        item.save()
        detail_url = self.url(
            "core:evidence:detail",
            case_id=self.case.pk,
            kind="text",
            evidence_id=item.pk,
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, timezone_id="America/Toronto") as (
                    context,
                    page,
                ),
            ):
                self.sign_in(page)
                self.assertTrue(
                    any(
                        cookie["name"] == "pandect_timezone"
                        and cookie["value"] == "America/Toronto"
                        for cookie in context.cookies()
                    )
                )
                page.goto(detail_url)
                info = self.open_evidence_panel(page, "info")
                expect(info).to_contain_text("30 Jun 2026, 20:30 EDT")
                for width, height, label in (
                    (1440, 900, "desktop"),
                    (1440, 1024, "tall-desktop"),
                    (768, 1024, "tablet"),
                    (390, 844, "mobile"),
                    (320, 844, "reflow"),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"timezone-evidence-{label}")
                page.goto(self.url("account_timezone"))
                expect(page.locator("main")).to_contain_text("America/Toronto")
                for width, height, label in (
                    (1440, 900, "desktop"),
                    (1440, 1024, "tall-desktop"),
                    (768, 1024, "tablet"),
                    (390, 844, "mobile"),
                    (320, 844, "reflow"),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"timezone-settings-{label}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "timezone-settings-large-text")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "timezone-settings-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "timezone-settings-forced-colors")
                page.emulate_media(forced_colors="none")
                field = page.get_by_label("Timezone", exact=True)
                search = page.get_by_label("Find a timezone by city or region")
                search.fill("kolkata")
                expect(field.locator("option")).to_have_count(2)
                expect(field).to_have_value("")
                search.press("Enter")
                expect(field).to_be_focused()
                field.select_option("Asia/Kolkata")
                page.get_by_role("button", name="Save changes").press("Enter")
                expect(page.get_by_role("status")).to_contain_text("Timezone saved")
                expect(page.locator("main")).to_contain_text("Asia/Kolkata")
                page.goto(detail_url)
                info = self.open_evidence_panel(page, "info")
                expect(info).to_contain_text("01 Jul 2026, 06:00 IST")
                # Restore automatic mode before testing the next browser engine.
                page.goto(self.url("account_timezone"))
                page.get_by_label("Timezone", exact=True).select_option("")
                page.get_by_role("button", name="Save changes").click()
                expect(page.locator("main")).to_contain_text("America/Toronto")

    def test_upload_queue_timezone_label_matches_saved_collection_time(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, timezone_id="America/Toronto") as (_, page),
            ):
                self.sign_in(page)
                for query, mode in (("", "bulk"), ("?kind=document", "single")):
                    page.goto(
                        self.url("core:evidence:create", case_id=self.case.pk) + query
                    )
                    filename = f"{engine}-{mode}-timezone.txt"
                    file = page.locator('input[type="file"]')
                    self.assertEqual(
                        file.evaluate("input => input.multiple"), mode == "bulk"
                    )
                    file.set_input_files(
                        {
                            "name": filename,
                            "mimeType": "text/plain",
                            "buffer": filename.encode(),
                        }
                    )
                    if mode == "bulk":
                        details = page.locator(".upload-entry")
                    else:
                        expect(page.locator(".upload-entry")).to_have_count(0)
                        page.get_by_label("Title").fill("Single-file evidence")
                        details = page.locator("[data-additional-evidence-details]")
                    details.locator("summary").press("Enter")
                    collected = details.get_by_label(
                        "Source collected at (America/Toronto)", exact=True
                    )
                    expect(collected).to_be_visible()
                    collected.fill("2026-07-01T09:15")
                    collected.scroll_into_view_if_needed()
                    self.capture(page, engine, f"queue-timezone-{mode}")
                    page.get_by_role("button", name="Upload file", exact=True).click()
                    if mode == "bulk":
                        expect(details).to_have_attribute("data-state", "added")
                    else:
                        expect(
                            page.get_by_role("heading", name="Single-file evidence")
                        ).to_be_visible()
                    record = self.db(
                        DocumentEvidence.objects.get,
                        case=self.case,
                        original_filename=filename,
                    )
                    self.assertEqual(
                        record.collected_at, datetime(2026, 7, 1, 13, 15, tzinfo=UTC)
                    )

    def test_timezone_setting_works_without_javascript(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("account_timezone"))
                page.get_by_label("Timezone", exact=True).select_option(
                    "America/Toronto"
                )
                page.get_by_role("button", name="Save changes").press("Enter")
                expect(page.get_by_role("status")).to_have_text("Timezone saved.")
                expect(page.locator("main")).to_contain_text(
                    "Times are currently shown in America/Toronto"
                )
                page.goto(
                    self.url("core:evidence:create", case_id=self.case.pk)
                    + "?kind=text"
                )
                page.locator("[data-additional-evidence-details] > summary").press(
                    "Enter"
                )
                expect(
                    page.get_by_label("Source collected at (America/Toronto)")
                ).to_be_visible()

    def test_filtered_case_directory_returns_from_account(self):
        directory_path = reverse("cases:case_list")

        def wait_for_directory(page, query, *, page_number=None):
            expected = {"q": [query], "ownership": ["owned"]}
            if page_number is not None:
                expected["page"] = [str(page_number)]

            def matches(url):
                target = urlsplit(url)
                return (
                    target.path == directory_path and parse_qs(target.query) == expected
                )

            page.wait_for_url(matches, wait_until="domcontentloaded")

        Case.objects.bulk_create(
            [
                Case(owner=self.owner, name=f"Harbour Route {number:02}")
                for number in range(26)
            ]
        )
        for engine in self.engines:
            for scripting in (False, True):
                with (
                    self.subTest(engine=engine, scripting=scripting),
                    self.browser_page(engine, java_script_enabled=scripting) as (
                        _,
                        page,
                    ),
                ):
                    self.sign_in(page)
                    account = page.get_by_role("link", name="Account", exact=True)
                    expect(account).to_have_attribute("href", reverse("account_email"))
                    page.get_by_label("Ownership", exact=True).select_option("owned")
                    search = page.get_by_role(
                        "searchbox", name="Search cases", exact=True
                    )
                    search.fill("Harbour")
                    page.get_by_role("button", name="Search", exact=True).click()
                    wait_for_directory(page, "Harbour")
                    page.get_by_role("link", name="Next", exact=True).click()
                    wait_for_directory(page, "Harbour", page_number=2)
                    account.click()
                    page.get_by_role("link", name="Back to all cases").click()
                    wait_for_directory(page, "Harbour", page_number=2)
                    search.fill("Harbour Route")
                    if not scripting:
                        page.get_by_role("button", name="Search", exact=True).click()
                    wait_for_directory(page, "Harbour Route")
                    account.click()
                    page.get_by_role("link", name="Timezone", exact=True).click()
                    page.get_by_label("Timezone", exact=True).select_option(
                        "America/Toronto"
                    )
                    page.get_by_role("button", name="Save changes").click()
                    expect(page.get_by_role("status")).to_contain_text("Timezone saved")
                    page.get_by_role("link", name="Back to all cases").click()
                    wait_for_directory(page, "Harbour Route")
                    expect(search).to_have_value("Harbour Route")
