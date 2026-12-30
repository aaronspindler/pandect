"""SMS estimation stays in the browser with no draft or destination transfer."""

from urllib.parse import urlsplit

from django.test import override_settings
from playwright.sync_api import expect

from cases.models import CaseMembership
from config.tests.browser_base import CaseBrowserTestCase


@override_settings(PANDECT_AIRGAP=True)
class SMSEstimateBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "sms-estimate"

    def open_estimator(self, page):
        self.authenticate(page)
        page.goto(self.url("phone:conversation_list", case_id=self.case.pk))
        page.get_by_role("link", name="Estimate SMS cost").press("Enter")
        expect(page.get_by_role("heading", name="Estimate SMS cost")).to_be_visible()

    def test_profiles_count_complete_characters_and_preserve_wording(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.open_estimator(page)
                draft = page.get_by_label("Message", exact=True)
                profile = page.get_by_label("Sender and route")
                status = page.locator("#sms-total")
                rows = page.locator("#sms-rows")
                expect(status).to_contain_text("Enter a message")
                # Two-unit characters and combined emoji cannot straddle a part.
                for message, encoding, units, parts in (
                    ("a" * 160, "GSM-7", 160, [160]),
                    ("a" * 161, "GSM-7", 161, [153, 8]),
                    ("a" * 306, "GSM-7", 306, [153, 153]),
                    ("a" * 307, "GSM-7", 307, [153, 153, 1]),
                    ("[" * 80, "GSM-7", 160, [160]),
                    ("a" * 152 + "[" + "a" * 152, "GSM-7", 306, [152, 153, 1]),
                    ("“" + "a" * 69, "Unicode", 70, [70]),
                    ("字" + "a" * 70, "Unicode", 71, [67, 4]),
                    ("🚲" + "a" * 133, "Unicode", 135, [67, 67, 1]),
                    ("a" * 66 + "🚲" + "a" * 66, "Unicode", 134, [66, 67, 1]),
                    ("🇨🇦" + "a" * 66, "Unicode", 70, [70]),
                    ("🇨🇦" + "a" * 67, "Unicode", 71, [67, 4]),
                    ("a" * 64 + "🇨🇦" + "a" * 66, "Unicode", 134, [64, 67, 3]),
                    ("[" + "日" * 69, "Unicode", 70, [70]),
                    ("a" * 1600, "GSM-7", 1600, [153] * 10 + [70]),
                ):
                    with self.subTest(encoding=encoding, units=units, parts=parts):
                        draft.fill(message)
                        expect(status).to_contain_text(f"{len(parts)} segment")
                        expect(status).to_contain_text("Cost unavailable")
                        expect(rows).to_contain_text(f"{encoding} · {units} units")
                        if len(parts) > 1:
                            expect(rows).to_contain_text(" + ".join(map(str, parts)))
                        expect(draft).to_have_value(message)
                        self.assertEqual(
                            rows.locator(".sms-copy").text_content(), message
                        )
                draft.fill("A" * 306)
                profile.select_option("toll-free")
                expect(rows).to_contain_text("152 + 152 + 2")
                draft.fill("日" * 134)
                expect(rows).to_contain_text("66 + 66 + 2")
                draft.fill("a" * 1601)
                expect(status).to_contain_text("exceeds")
                draft.fill("日" * 701)
                expect(status).to_contain_text("exceeds")
                profile.select_option("unknown")
                expect(status).to_contain_text("unsupported")
                expect(rows.locator("li")).to_have_count(0)
                expect(draft).to_have_value("日" * 701)

    def test_reviewed_totals_and_local_draft(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine) as (context, page),
            ):
                requests = []
                context.on(
                    "request",
                    lambda request, recorded=requests: recorded.append(
                        (request.url, request.post_data or "")
                    ),
                )
                self.open_estimator(page)
                draft = page.get_by_label("Message", exact=True)
                status = page.locator("#sms-total")
                rows = page.locator("#sms-rows li")
                # Disconnect after opening. No calculator or provider is needed.
                context.set_offline(True)
                draft.fill("Hello {name}. Review the note at {link}")
                expect(status).to_contain_text("name")
                names = page.get_by_label("Names", exact=True)
                names.fill("Robin\nZoë\n李")
                link = page.get_by_label("Final link", exact=True)
                for field in (draft, names, link):
                    expect(field).to_have_attribute("autocapitalize", "off")
                    expect(field).to_have_attribute("autocorrect", "off")
                wrapped = "https://example.test/fictional-\nreceipt-7100"
                link.focus()
                page.keyboard.insert_text(wrapped)
                self.assertEqual(link.input_value(), wrapped)
                expect(status).to_contain_text("without spaces or line breaks")
                expect(rows).to_have_count(0)
                link.fill("https://example.test/fictional-receipt-7100")
                page.get_by_label("Currency", exact=True).fill("cad")
                rate = page.get_by_label("Rate per segment", exact=True)
                rate.fill("0.0075")
                page.get_by_label("Rate source", exact=True).fill(
                    "Fictional rate sheet"
                )
                expect(rows).to_have_count(3)
                expect(rows.nth(0)).to_contain_text("GSM-7")
                expect(rows.nth(1)).to_contain_text("Unicode")
                expect(status).to_contain_text("0 of 3 reviewed")
                checks = rows.get_by_role("checkbox")
                checks.nth(0).press("Space")
                checks.nth(2).check()
                expect(status).to_contain_text("2 of 3 reviewed")
                expect(status).to_contain_text("CAD 0.0225")
                for scheme in ("light", "dark"):
                    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
                    self.assert_viewport_reflow(page, engine, scheme)
                link.fill("https://example.test/r")
                expect(status).to_contain_text("0 of 3 reviewed")
                expect(rows.nth(2)).to_contain_text("1 segment")
                checks.nth(2).check()
                expect(status).to_contain_text("CAD 0.0075")
                names.fill("Sophie\nZoë\n李")
                expect(status).to_contain_text("0 of 3 reviewed")
                expect(rows.nth(0)).to_contain_text("Hello Sophie.")
                checks.nth(0).check()
                page.get_by_label("Sender and route").select_option("toll-free")
                expect(rate).to_have_value("")
                expect(status).to_contain_text("0 of 3 reviewed")
                expect(rows.nth(0)).to_contain_text("Cost unavailable")
                rate.fill("-0.01")
                expect(rate).to_have_attribute("aria-invalid", "true")
                expect(rows.nth(0)).to_contain_text("Cost unavailable")
                rate.fill("0")
                expect(rows.nth(0)).to_contain_text("CAD 0.00")
                names.fill("Robin\n" * 20 + "Li")
                expect(status).to_contain_text("20")
                expect(rows).to_have_count(0)
                sentinel = "fictional-only-4415"
                draft.fill(sentinel + " <img src=/bad> +15550105237")
                expect(rows.first).to_contain_text(sentinel)
                expect(rows.locator("img, a")).to_have_count(0)
                self.assertFalse(
                    page.evaluate(
                        "term => [localStorage, sessionStorage, history.state]"
                        ".some(item => JSON.stringify(item).includes(term))",
                        sentinel,
                    )
                )
                context.set_offline(False)
                page.get_by_role("link", name="Back to conversations").click()
                expect(
                    page.get_by_role("heading", name="Conversations", exact=True)
                ).to_be_visible()
                page.go_back()
                expect(draft).to_have_value("")
                for url, body in requests:
                    self.assertEqual(
                        urlsplit(url).hostname, urlsplit(self.live_server_url).hostname
                    )
                    for private in (
                        sentinel,
                        "fictional-receipt-71",
                        "15550105237",
                        "Sophie",
                    ):
                        self.assertNotIn(private, url + body)

    def test_revoked_editor_loses_the_in_memory_draft(self):
        editor = self.make_user("estimator-editor")
        for engine in self.engines:
            membership = CaseMembership.objects.create(
                case=self.case, user=editor, role="editor"
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, editor)
                page.goto(self.url("phone:sms_estimate", case_id=self.case.pk))
                draft = page.get_by_label("Message", exact=True)
                draft.fill("Fictional estimate for {name}")
                page.get_by_label("Names", exact=True).fill("Jane")
                expect(page.locator(".sms-copy")).to_contain_text(
                    "Fictional estimate for Jane"
                )
                self.db(membership.delete)
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                expect(draft).to_have_count(0)
                expect(page.locator("body")).not_to_contain_text("Fictional estimate")
                page.get_by_role("link", name="All cases", exact=True).click()
                expect(
                    page.get_by_role("heading", name="All cases", exact=True)
                ).to_be_visible()

    def test_manual_limits_without_scripts(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.open_estimator(page)
                expect(page.get_by_label("Message", exact=True)).to_be_hidden()
                expect(
                    page.get_by_text("Count segments manually", exact=True)
                ).to_be_visible()
                expect(page.locator("#sms-limits")).to_contain_text("153")
                expect(page.locator("#sms-limits")).to_contain_text("66")
                page.get_by_role("link", name="Back to conversations").press("Enter")
                expect(
                    page.get_by_role("heading", name="Conversations", exact=True)
                ).to_be_visible()
