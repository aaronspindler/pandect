"""Explicit Playwright journeys for person social account."""

from playwright.sync_api import expect

from config.tests.browser_base import CaseBrowserTestCase
from people.models import Person


class PersonSocialAccountBrowserTests(CaseBrowserTestCase):
    def test_person_social_accounts_journey(self):
        person = Person.objects.create(case=self.case, first_name="Alex Browser")
        long_name_person = Person.objects.create(
            case=self.case, first_name="SyntheticName" * 10
        )
        detail_url = self.url(
            "people:detail", case_id=self.case.pk, person_id=person.pk
        )
        username = f"@Alex_Example@{'synthetic' * 10}.example.test"
        source = "Synthetic profile citation"

        def capture_layouts(page, engine, screen):
            for width, height in ((1440, 900), (320, 844)):
                page.set_viewport_size({"width": width, "height": height})
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"),
                    width + 1,
                    f"{engine}: {screen} overflow at {width}px",
                )
                if width == 320:
                    heading = (
                        page.get_by_role("heading", name="Social accounts", exact=True)
                        if screen == "detail"
                        else page.get_by_role("heading", level=1)
                    )
                    heading.evaluate("element => element.scrollIntoView()")
                self.capture(page, engine, f"person-social-{screen}-{width}x{height}")

        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(detail_url)
                accounts = page.get_by_role("region", name="Social accounts")
                accounts.locator("summary").press("Enter")
                add_link = accounts.get_by_role("link", name="Add social account")
                add_link.focus()
                expect(add_link).to_be_focused()
                add_link.press("Enter")

                platform_field = page.get_by_label("Platform", exact=True)
                platform_field.fill("Mastodon")
                platform_field.focus()
                platform_field.press("Tab")
                username_field = page.get_by_label("Username", exact=True)
                expect(username_field).to_be_focused()
                self.assertNotEqual(
                    username_field.evaluate(
                        "node => getComputedStyle(node).outlineStyle"
                    ),
                    "none",
                )
                username_field.fill(username)
                username_field.press("Tab")
                source_field = page.get_by_label("Source / citation", exact=True)
                expect(source_field).to_be_focused()
                source_field.fill(source)
                capture_layouts(page, engine, "add")
                page.get_by_role("button", name="Add social account").press("Enter")

                expect(page).to_have_url(detail_url + "#social-accounts")
                expect(accounts.get_by_text(username, exact=True)).to_be_visible()
                expect(accounts.get_by_text(source, exact=True)).to_be_visible()
                capture_layouts(page, engine, "detail")
                accounts.get_by_role(
                    "link", name=f"Edit social account for Mastodon {username}"
                ).press("Enter")
                expect(username_field).to_have_value(username)
                updated_source = "Updated synthetic profile citation"
                source_field.fill(updated_source)
                page.get_by_role("button", name="Save changes", exact=True).press(
                    "Enter"
                )
                expect(accounts.get_by_text(updated_source, exact=True)).to_be_visible()

                accounts.get_by_role(
                    "link", name=f"Edit social account for Mastodon {username}"
                ).press("Enter")
                page.get_by_role("link", name="Remove social account").press("Enter")
                expect(
                    page.get_by_role("heading", name="Remove social account?")
                ).to_be_visible()
                capture_layouts(page, engine, "remove")
                confirm = page.get_by_role("checkbox")
                confirm.focus()
                confirm.press("Space")
                expect(confirm).to_be_checked()
                page.get_by_role("button", name="Remove social account").press("Enter")
                expect(page).to_have_url(detail_url + "#social-accounts")
                if not accounts.locator("details").evaluate("el => el.open"):
                    accounts.locator("summary").press("Enter")
                expect(
                    accounts.get_by_text("No social accounts recorded.")
                ).to_be_visible()

                page.goto(
                    self.url(
                        "socialmedia:social_account_create",
                        case_id=self.case.pk,
                        person_id=long_name_person.pk,
                    )
                )
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
