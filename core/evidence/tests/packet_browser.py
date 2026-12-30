"""Choose, review and download an evidence packet with and without JavaScript."""

import re
from pathlib import Path

from django.test import override_settings
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from people.models import Person
from phone.models import TextMessageEvidence
from text.models import TextEvidence


class EvidencePacketBrowserTests(BrowserTestCase):
    artifact_subdirectory = "evidence-packet"

    @override_settings(PANDECT_AIRGAP=True)
    def test_review_context_and_walk_through_only_selected_exhibits(self):
        self.owner = self.make_user("brief-presenter")
        case = Case.objects.create(owner=self.owner, name="Private meeting")
        sender = Person.objects.create(case=case, first_name="Reese")
        TextMessageEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Evening message",
            sender=sender,
            recipient=sender,
            body="I met Avery at six.",
        )
        TextEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Gate interview",
            body="The east gate was locked. Signed by Morgan.",
        )
        for engine in self.engines:
            for javascript in (True, False):
                with (
                    self.subTest(engine=engine, javascript=javascript),
                    self.browser_page(engine, java_script_enabled=javascript) as (
                        _,
                        page,
                    ),
                ):
                    self.authenticate(page)
                    page.goto(self.url("core:evidence:packet", case_id=case.pk))
                    for name in ("I met Avery", "Gate interview"):
                        page.get_by_role("checkbox", name=name).check()
                    page.get_by_role("button", name="Add selected sources").press(
                        "Enter"
                    )
                    page.get_by_role("button", name="Prepare exhibits").press("Enter")
                    page.get_by_label("Packet title").fill("Access review")
                    for number, (source, title, role, wording, text) in enumerate(
                        (
                            (
                                "Text message",
                                "Meeting",
                                "support",
                                "redacted",
                                "I met [redacted] at six.",
                            ),
                            (
                                "Gate interview",
                                "Gate closure",
                                "contrary",
                                "quote",
                                "The east gate was locked.",
                            ),
                        ),
                        1,
                    ):
                        row = page.locator("fieldset").filter(has_text=source)
                        row.get_by_label("Exhibit number").fill(str(number))
                        row.get_by_label("Exhibit title").fill(title)
                        row.get_by_label("Role in the packet").select_option(role)
                        row.get_by_label("Wording", exact=True).select_option(wording)
                        row.get_by_label("Source citation").fill(f"Record {number}")
                        row.get_by_label("Text to disclose").fill(text)
                    page.get_by_role("button", name="Preview packet").press("Enter")
                    expect(page.locator(".packet-private del")).to_have_text("Avery")
                    expect(page.locator(".packet-private mark")).to_have_count(3)
                    expect(page.locator(".packet-preview")).not_to_contain_text("Avery")
                    if javascript:
                        self.assert_viewport_reflow(page, engine, "quote-context")
                    confirm = page.get_by_label("I checked the quotations")
                    confirm.check()
                    page.get_by_role(
                        "button", name="Use reviewed exhibits in a brief"
                    ).press("Enter")
                    page.get_by_label("Evidence cutoff").fill("2026-11-20")
                    page.get_by_label("Investigator interpretation").fill(
                        "Keep this conclusion private."
                    )
                    page.get_by_role("button", name="Save draft").press("Enter")
                    confirm.check()
                    page.get_by_role("button", name="Issue reviewed revision 1").press(
                        "Enter"
                    )
                    self.check_schedules(page, engine, javascript)
                    page.get_by_label("Exhibit 1 · Meeting").check()
                    page.get_by_label("Exhibit 2 · Gate closure").check()
                    page.get_by_role("button", name="Start walkthrough").press("Enter")
                    expect(page.locator("h1")).to_have_text("Exhibit 1 · Meeting")
                    expect(page.locator("main")).to_contain_text("I met [redacted]")
                    for private in (
                        "Avery",
                        "Private meeting",
                        "Gate closure",
                        "Keep this conclusion private.",
                    ):
                        self.assertNotIn(private, page.content())
                    if javascript:
                        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                        self.assert_viewport_reflow(page, engine, "quote-walkthrough")
                        if engine == "chromium":
                            page.emulate_media(forced_colors="active")
                            self.capture(page, engine, "quote-forced-colors")
                    page.get_by_role("link", name="Next excerpt").press("Enter")
                    expect(page.locator("h1")).to_have_text("Exhibit 2 · Gate closure")
                    self.assertNotIn("Morgan", page.content())
                    page.get_by_role("link", name="Open private original").press(
                        "Enter"
                    )
                    # Fragment focus can move after the reader text appears.
                    page.wait_for_url("**#cited-passage")
                    passage = page.locator("#cited-passage")
                    expect(passage).to_be_focused()
                    expect(passage).to_contain_text("The east gate was locked.")
                    page.get_by_role("link", name="Back to walkthrough").press("Enter")
                    page.wait_for_url("**#excerpt-2")
                    expect(page.locator("#excerpt-2")).to_be_focused()
                    expect(page.locator("h1")).to_have_text("Exhibit 2 · Gate closure")
                    page.get_by_role("link", name="Previous excerpt").press("Enter")
                    expect(page.locator("h1")).to_have_text("Exhibit 1 · Meeting")
                    page.get_by_role("link", name="End walkthrough").press("Enter")
                    expect(page.locator("#walkthrough")).to_be_visible()

    def check_schedules(self, page, engine, javascript):
        if javascript:
            page.get_by_text("Check for private terms", exact=True).press("Enter")
            terms = page.get_by_label("Words or identifiers to withhold")
            terms.fill("Avery\nMorgan")
            expect(page.locator("[data-check-status]")).to_contain_text(
                "No matching words"
            )
            terms.fill("Meeting\n2026-11-20\nRecord 2\nKeep this conclusion")
            for label, name in (
                ("Exhibit 1 title", "exhibit-1-title"),
                ("Exhibit 2 source citation", "exhibit-2-citation"),
                ("evidence cutoff", "cutoff"),
                ("interpretation", "conclusion"),
            ):
                expect(
                    page.get_by_role("link", name=f"Edit {label}")
                ).to_have_attribute("href", re.compile(f"#id_{name}$"))
            page.get_by_role("button", name="Download CSV schedule").press("Enter")
            approve = page.get_by_label("I reviewed this copy")
            expect(approve).to_be_focused()
            approve.check()
        for ext in ("csv", "json"):
            page.get_by_text(f"Preview {ext.upper()} schedule", exact=True).press(
                "Enter"
            )
            output = page.locator(f'[data-schedule="{ext}"]')
            expect(output).to_be_visible()
            if javascript:
                output.scroll_into_view_if_needed()
                self.assert_viewport_reflow(page, engine, f"schedule-{ext}")
            with page.expect_download() as event:
                page.get_by_role(
                    "button", name=f"Download {ext.upper()} schedule"
                ).press("Enter")
            saved = Path(event.value.path()).read_text(encoding="utf-8")
            self.assertEqual(saved, output.text_content())
            self.assertIn("I met [redacted] at six.", saved)
            self.assertIn("Contrary material", saved)
            for withheld in (
                "Avery",
                "Morgan",
                "Keep this conclusion",
                "Private meeting",
            ):
                self.assertNotIn(withheld, saved)

    def test_check_across_filters_and_pages_then_add_explicitly(self):
        self.owner = self.make_user("packet-selector")
        case = Case.objects.create(owner=self.owner, name="Packet selection")
        for number in range(26):
            TextEvidence.objects.create(
                case=case,
                uploaded_by=self.owner,
                title=f"Report {number:02}",
                body=f"Synthetic report {number}.",
            )
        for engine in self.engines:
            for javascript in (True, False):
                with (
                    self.subTest(engine=engine, javascript=javascript),
                    self.browser_page(engine, java_script_enabled=javascript) as (
                        _,
                        page,
                    ),
                ):
                    self.authenticate(page)
                    page.goto(self.url("core:evidence:packet", case_id=case.pk))
                    first = page.get_by_role("checkbox", name="Report 25")
                    last = page.get_by_role("checkbox", name="Report 00")
                    apply = page.get_by_role("button", name="Apply filters")
                    add = page.get_by_role("button", name="Add selected sources")
                    expect(add).to_have_count(2)
                    expect(add.first).to_be_in_viewport()
                    first.check()
                    apply.press("Enter")
                    expect(first).to_be_checked()
                    page.get_by_role("button", name="Next page").press("Enter")
                    expect(first).to_be_checked()
                    expect(
                        page.get_by_role("group", name="Checked outside these results")
                    ).to_contain_text("Report 25")
                    last.check()
                    if javascript:
                        expect(page.locator(".packet-add")).to_contain_text(
                            "2 checked · 0 in packet"
                        )
                        self.capture(page, engine, "pending-second-page")
                    page.get_by_label("Evidence type").select_option("image")
                    apply.press("Enter")
                    expect(first).to_be_checked()
                    expect(last).to_be_checked()
                    expect(
                        page.get_by_role("heading", name="Selected sources (0 of 12)")
                    ).to_be_visible()
                    page.get_by_role("button", name="Clear filters").press("Enter")
                    expect(first).to_be_checked()
                    expect(last).to_be_checked()
                    page.set_viewport_size({"width": 320, "height": 844})
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    if javascript:
                        self.capture(page, engine, "pending-mobile")
                    add.first.press("Enter")
                    expect(
                        page.get_by_role("heading", name="Selected sources (2 of 12)")
                    ).to_be_visible()
                    expect(page.locator(".packet-selected-list")).to_contain_text(
                        "Report 25"
                    )
                    expect(page.locator(".packet-selected-list")).to_contain_text(
                        "Report 00"
                    )
                    if javascript:
                        expect(page.locator(".packet-add")).to_contain_text(
                            "0 checked · 2 in packet"
                        )

    @override_settings(PANDECT_AIRGAP=True)
    def test_terms_stay_local_across_preview_edits_and_a_reordered_download(self):
        self.owner = self.make_user("packet-terms")
        case = Case.objects.create(owner=self.owner, name="Private packet case")
        for title in ("First", "Second"):
            TextEvidence.objects.create(
                case=case, uploaded_by=self.owner, title=title, body="Private original"
            )
        sentinel = "quay-private-token"
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine) as (context, page),
            ):
                self.authenticate(page)
                requests = []
                context.on(
                    "request",
                    lambda request, recorded=requests: recorded.append(
                        (request.url, request.post_data or "")
                    ),
                )
                page.goto(self.url("core:evidence:packet", case_id=case.pk))
                for title in ("First", "Second"):
                    page.get_by_role("checkbox", name=f"{title} · Text").check()
                page.get_by_role("button", name="Add selected sources").click()
                page.get_by_role("button", name="Prepare exhibits").click()
                page.get_by_label("Packet title").fill("Handoff")
                for slot in (1, 2):
                    page.locator(f"#id_exhibit-{slot}-number").fill(
                        "02" if slot == 1 else "1"
                    )
                    page.locator(f"#id_exhibit-{slot}-title").fill(
                        "Rowan Vale" if slot == 1 else "Valentine"
                    )
                    page.locator(f"#id_exhibit-{slot}-citation").fill(f"Page {slot}")
                    page.locator(f"#id_exhibit-{slot}-excerpt").fill("Name withheld")
                page.get_by_text("Check for private terms", exact=True).press("Enter")
                terms = page.get_by_label("Words or identifiers to withhold")
                terms.fill("!!!")
                expect(page.locator("[data-check-status]")).to_contain_text(
                    "Check unavailable"
                )
                page.get_by_role("button", name="Clear terms").press("Enter")
                expect(terms).to_have_value("")
                terms.fill(f"{sentinel}\nROWAN—  Vale\nHandoff")
                warnings = page.locator("[data-check-fields]")
                expect(warnings.locator("li")).to_have_count(2)
                expect(
                    warnings.get_by_role("button", name="Edit selected source 1 title")
                ).to_be_visible()
                page.locator("#id_exhibit-1-include_checksum").check()
                checksum = page.locator("fieldset[data-checksum]").first.get_attribute(
                    "data-checksum"
                )
                page.get_by_role("button", name="Preview packet").press("Enter")
                expect(
                    page.get_by_role("heading", name="Review evidence packet")
                ).to_be_visible()
                expect(terms).to_have_value(f"{sentinel}\nROWAN—  Vale\nHandoff")
                hit = warnings.get_by_role("button", name="Edit Exhibit 2 title")
                expect(hit.locator("..")).to_contain_text("3 matches · List line 2")
                expect(
                    warnings.get_by_role("button", name="Edit packet title").locator(
                        ".."
                    )
                ).to_contain_text("2 matches")
                for scheme in ("light", "dark"):
                    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
                    self.assert_viewport_reflow(page, engine, f"terms-{scheme}")
                terms.fill(f"{checksum}\nSource excerpt\nInvestigator paraphrase")
                for label in ("source checksum", "role", "wording"):
                    expect(
                        warnings.get_by_role("button", name=f"Edit Exhibit 2 {label}")
                    ).to_be_visible()
                terms.fill(f"{sentinel}\nRowan Vale")
                hit.press("Enter")
                title = page.locator("#id_exhibit-1-title")
                expect(title).to_be_focused()
                title.fill("Rowan")
                cite = page.locator("#id_exhibit-1-citation")
                cite.fill("Vale")
                expect(
                    warnings.get_by_text("Possible split", exact=False)
                ).to_have_count(2)
                title.fill("Interview")
                cite.fill("Rowan Vale")
                terms.fill(f"{sentinel}\nRowan Vale\nVale")
                page.get_by_role("button", name="Preview packet").press("Enter")
                expect(warnings.locator("li")).to_have_count(1)
                citation = warnings.get_by_role(
                    "button", name="Edit Exhibit 2 source citation"
                )
                expect(citation).to_be_visible()
                terms.fill(f"{sentinel}\nRowan Vale")
                expect(citation.locator("..")).to_contain_text("1 match")
                citation.press("Enter")
                expect(cite).to_be_focused()
                cite.fill("Line 2")
                page.get_by_role("button", name="Preview packet").press("Enter")
                expect(page.locator("[data-check-status]")).to_contain_text(
                    "No matching words"
                )
                approve = page.get_by_label("I reviewed this copy")
                download = page.get_by_role("button", name="Download evidence packet")
                download.press("Enter")
                expect(approve).to_be_focused()
                approve.check()
                terms.fill(f"{sentinel}\nRowan Vale\nUndated")
                expect(approve).not_to_be_checked()
                expect(
                    warnings.get_by_role("button", name="Edit Exhibit 2 date")
                ).to_be_visible()
                terms.fill(f"{sentinel}\nRowan Vale")
                approve.check()
                with page.expect_download() as event:
                    download.press("Enter")
                output = Path(event.value.path()).read_text()
                self.assertIn("Valentine", output)
                for private in (
                    "Rowan Vale",
                    sentinel,
                    "Possible split",
                    "Private original",
                ):
                    self.assertNotIn(private, output)
                # An expired selection must not leave an actionable old preview.
                page.locator("input[name=selection]").evaluate("el => el.value = ''")
                page.get_by_role("button", name="Edit packet", exact=True).click()
                expect(
                    page.get_by_role("alert").filter(has_text="no longer available")
                ).to_be_focused()
                expect(
                    page.get_by_role("link", name="Back to selected sources")
                ).to_be_visible()
                expect(download).to_have_count(0)
                expect(terms).to_have_value("")
                self.assertTrue(any(body for _, body in requests))
                self.assertFalse(any(sentinel in url + body for url, body in requests))
                self.assertFalse(
                    page.evaluate(
                        "term => [localStorage,sessionStorage,history.state]"
                        ".some(s => JSON.stringify(s).includes(term))",
                        sentinel,
                    )
                )

    def test_local_terms_clear_on_lost_packet_access_or_session(self):
        self.owner = self.make_user("packet-access")
        case = Case.objects.create(owner=self.owner, name="Private packet case")
        TextEvidence.objects.create(
            case=case, uploaded_by=self.owner, title="Interview", body="Synthetic text."
        )
        for engine in self.engines:
            for change in ("denial", "session", "role"):
                with (
                    self.subTest(engine=engine, change=change),
                    self.browser_page(engine) as (_, page),
                ):
                    self.authenticate(page)
                    page.goto(self.url("core:evidence:packet", case_id=case.pk))
                    page.get_by_role("checkbox", name="Interview · Text").check()
                    page.get_by_role("button", name="Add selected sources").click()
                    page.get_by_role("button", name="Prepare exhibits").click()
                    page.get_by_label("Packet title", exact=True).fill(
                        "Private handoff"
                    )
                    page.get_by_label("Exhibit title", exact=True).fill("Interview")
                    page.get_by_label("Source citation", exact=True).fill("Page 1")
                    page.get_by_label("Text to disclose").fill("Reviewed excerpt")
                    page.get_by_text("Check for private terms", exact=True).click()
                    terms = page.get_by_label("Words or identifiers to withhold")
                    terms.fill("Interview")
                    page.get_by_role("button", name="Preview packet").click()
                    edit = page.get_by_role("button", name="Edit packet", exact=True)
                    expect(edit).to_be_visible()
                    # Retry a connection failure. Clear the page on lost access.
                    page.route(page.url, lambda route: route.abort(), times=1)
                    edit.click()
                    expect(page.locator("[data-check-status]")).to_contain_text("retry")
                    expect(terms).to_have_value("Interview")

                    def respond(route, changed=change):
                        if changed == "denial":
                            return route.fulfill(status=403, body="")
                        response = route.fetch()
                        if changed == "session":
                            return route.fulfill(
                                response=response,
                                headers=response.headers
                                | {"x-pandect-session": "other"},
                            )
                        route.fulfill(
                            response=response,
                            body=response.text().replace(
                                'data-case-role="owner"', 'data-case-role="editor"'
                            ),
                        )

                    page.route(page.url, respond, times=1)
                    edit.click()
                    expect(
                        page.get_by_role(
                            "heading", name="Your session or access changed"
                        )
                    ).to_be_focused()
                    expect(terms).to_have_count(0)
                    expect(page.locator(".packet-preview")).to_have_count(0)

    def test_editor_warns_before_discarding_disclosure_text(self):
        self.owner = self.make_user("packet-editor")
        case = Case.objects.create(owner=self.owner, name="Private packet case")
        TextEvidence.objects.create(
            case=case, uploaded_by=self.owner, title="Interview", body="Synthetic text."
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, self.owner)
                page.goto(self.url("core:evidence:packet", case_id=case.pk))
                page.get_by_role("checkbox", name="Interview · Text").check()
                page.get_by_role("button", name="Add selected sources").click()
                page.get_by_role("button", name="Prepare exhibits").click()
                field = page.get_by_label("Text to disclose")
                field.fill("Reviewed excerpt")
                self.assertFalse(
                    page.evaluate(
                        "window.dispatchEvent(new Event('beforeunload', "
                        "{cancelable:true}))"
                    )
                )
                expect(field).to_have_value("Reviewed excerpt")
                page.get_by_role("button", name="Change sources").click()
                page.get_by_role("checkbox", name="Important originals only").check()
                page.get_by_role("button", name="Apply filters").click()
                page.get_by_role("button", name="Clear filters").click()
                page.get_by_role("button", name="Return to exhibits").click()
                expect(field).to_have_value("Reviewed excerpt")
                expect(page.get_by_text("This field is required.")).to_have_count(0)
                page.get_by_label("Packet title", exact=True).fill("Packet after edits")
                page.get_by_label("Exhibit title", exact=True).fill("Interview")
                page.get_by_label("Source citation", exact=True).fill(
                    "Interview, line 1"
                )
                page.get_by_role("button", name="Preview packet").press("Enter")
                expect(page.get_by_text("Reviewed excerpt", exact=True)).to_be_visible()

    def test_review_a_case_brief_and_reopen_the_redacted_copy(self):
        self.owner = self.make_user("brief-owner")
        case = Case.objects.create(owner=self.owner, name="Cedar")
        TextEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Gate log",
            body="Private account name · gate closed.",
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page)
                page.goto(self.url("core:analysis:index", case_id=case.pk))
                page.get_by_role("link", name="Case briefs").press("Enter")
                page.get_by_role("link", name="Choose originals", exact=True).press(
                    "Enter"
                )
                page.get_by_role("checkbox", name="Gate log · Text").check()
                page.get_by_role("button", name="Add selected sources").press("Enter")
                page.get_by_role(
                    "link", name="Use selected originals in a case brief"
                ).press("Enter")
                page.get_by_role("link", name="Start a new brief").press("Enter")
                title = f"Gate review {engine}"
                page.get_by_label("Brief title").fill(title)
                page.get_by_label("Evidence cutoff").fill("2026-10-07")
                page.get_by_label("Investigator interpretation").fill(
                    "Access is disputed."
                )
                page.get_by_label("Open questions").fill("Who had the key?")
                page.get_by_label("Exhibit title").fill("Guard account")
                page.get_by_label("Role in the brief").select_option("contrary")
                page.get_by_label("Source citation").fill("Guard log, line 3")
                page.get_by_label("Source wording for disclosure").fill(
                    "[Name withheld] · gate closed."
                )
                self.assert_viewport_reflow(page, engine, "brief-edit")
                page.get_by_role("button", name="Save draft").press("Enter")
                page.get_by_role("link", name="Guard account · Text").press("Enter")
                page.get_by_role("link", name="Back to case brief").press("Enter")
                page.get_by_role("button", name="Issue reviewed revision 1").press(
                    "Enter"
                )
                page.get_by_role("link", name="Back to case briefs").press("Enter")
                page.get_by_role("link", name=title, exact=True).press("Enter")
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    self.assert_viewport_reflow(page, engine, f"brief-{theme}")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "brief-forced-colors")
                with page.expect_download() as event:
                    page.get_by_role(
                        "button", name="Download reviewed revision 1"
                    ).press("Enter")
                content = Path(event.value.path()).read_text(encoding="utf-8")
                self.assertIn("Who had the key?", content)
                self.assertIn("[Name withheld] · gate closed.", content)
                self.assertNotIn("Private account name", content)

    def test_brief_keeps_unsaved_wording_after_a_source_changes(self):
        self.owner = self.make_user("brief-editor")
        case = Case.objects.create(owner=self.owner, name="Cedar")
        source = TextEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Gate log",
            body="East gate closed.",
        )
        url = self.url("cases:briefs", case_id=case.pk)
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(f"{url}?kind=text&original={source.pk}")
                page.get_by_role("link", name="Start a new brief").press("Enter")
                page.get_by_label("Brief title").fill("Gate review")
                page.get_by_label("Evidence cutoff").fill("2026-10-07")
                page.get_by_label("Investigator interpretation").fill("One entry.")
                page.get_by_label("Exhibit title").fill("East gate")
                page.get_by_label("Source citation").fill("Log, line 2")
                wording = page.get_by_label("Source wording for disclosure")
                wording.fill("[Name withheld] closed the gate.")
                source.title = f"Corrected log {engine}"
                self.db(source.save, update_fields=["title", "edited_at"])
                page.get_by_role("button", name="Save draft").press("Enter")
                expect(
                    page.get_by_text("Copy your entries below", exact=False)
                ).to_be_visible()
                expect(wording).to_have_value("[Name withheld] closed the gate.")
                expect(page.get_by_label("Source citation")).to_have_value(
                    "Log, line 2"
                )
                wording.focus()
                self.assert_viewport_reflow(page, engine, "brief-recovery")

    def test_review_and_download_with_keyboard(self):
        self.owner = self.make_user("packet-owner")
        case = Case.objects.create(owner=self.owner, name="Private packet case")
        TextEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Private interview",
            body="Synthetic person's name appeared here.",
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("core:evidence:list", case_id=case.pk))
                page.get_by_role("link", name="Prepare evidence packet").click()
                page.get_by_role("checkbox", name="Private interview · Text").check()
                page.get_by_role("button", name="Add selected sources").press("Enter")
                expect(
                    page.get_by_role("heading", name="Selected sources (1 of 12)")
                ).to_be_visible()
                expect(
                    page.get_by_role("button", name="Add selected sources")
                ).to_have_count(0)
                expect(
                    page.get_by_role("navigation", name="Evidence pages")
                ).to_have_count(0)
                selected = page.get_by_role(
                    "heading", name="Selected sources (1 of 12)"
                )
                sources = page.get_by_role("heading", name="Case evidence")
                page.set_viewport_size({"width": 1440, "height": 900})
                self.assertGreater(
                    selected.bounding_box()["x"], sources.bounding_box()["x"]
                )
                page.get_by_label("Evidence type").select_option("image")
                page.get_by_role("button", name="Apply filters").press("Enter")
                expect(selected).to_be_visible()
                page.get_by_role("button", name="Clear filters").press("Enter")
                expect(page.get_by_label("Evidence type")).to_have_value("")
                expect(selected).to_be_visible()
                self.capture(page, engine, "packet-selection-desktop")
                page.set_viewport_size({"width": 390, "height": 844})
                self.assertGreater(
                    selected.bounding_box()["y"], sources.bounding_box()["y"]
                )
                jump = page.get_by_role("link", name="Selected sources (1)")
                expect(jump).to_be_visible()
                jump.press("Enter")
                expect(selected).to_be_in_viewport()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth - innerWidth"),
                    1,
                )
                self.capture(page, engine, "packet-selection-mobile")
                page.get_by_role("button", name="Prepare exhibits").click()
                page.get_by_label("Packet title").fill("Review copy")
                page.get_by_label("Exhibit title").fill("Interview excerpt")
                page.get_by_label("Role in the packet").select_option("contrary")
                page.get_by_label("Source citation").fill("Interview, line 1")
                page.get_by_label("Text to disclose").fill(
                    "[Name omitted]\nThe witness could not confirm it."
                )
                preview_heading = page.get_by_role(
                    "heading", name="Review evidence packet"
                )
                page.get_by_role("button", name="Preview packet").press("Enter")
                expect(preview_heading).to_be_visible()
                expect(page.get_by_text("Contrary material · Undated")).to_be_visible()
                page.get_by_role("button", name="Edit packet").press("Enter")
                expect(page.get_by_label("Text to disclose")).to_have_value(
                    "[Name omitted]\nThe witness could not confirm it."
                )
                page.get_by_role("button", name="Preview packet").press("Enter")
                expect(preview_heading).to_be_visible()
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
                    self.capture(page, engine, f"packet-preview-{width}x{height}")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "packet-preview-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "packet-preview-forced-colors")
                button = page.get_by_role("button", name="Download evidence packet")
                button.focus()
                expect(button).to_be_focused()
                with page.expect_download() as event:
                    button.press("Enter")
                download = event.value
                self.assertEqual(download.suggested_filename, "evidence-packet.html")
                content = Path(download.path()).read_text(encoding="utf-8")
                self.assertIn(
                    "[Name omitted]\nThe witness could not confirm it.", content
                )
                self.assertNotIn("Synthetic person's name", content)
                self.assertNotIn("Private packet case", content)
