"""Exercise private case navigation through real links and browser history."""

from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

from cases.models import Case, CaseMembership
from config.tests.browser_base import BrowserTestCase
from core.case_search.tests.fixtures import indexed
from core.models import AnalysisRun, CaseAnalysisBatch
from people.models import Person
from text.models import TextEvidence
from vehicle.models import Vehicle


class WorkspaceBrowserTests(BrowserTestCase):
    artifact_subdirectory = "workspace-navigation"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("workspace-owner")
        self.case = Case.objects.create(owner=self.owner, name="Synthetic navigation")
        for index in range(27):
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Record {index:02}",
                body=f"Synthetic text {index}.",
            )

    def test_back_restores_reading_position_without_moving_the_next_original(self):
        source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Long original",
            body="Synthetic field observations.\n" * 120,
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.set_viewport_size({"width": 1440, "height": 900})
                page.goto(self.url("core:evidence:list", case_id=self.case.pk))
                rows = page.locator(".evidence-row")
                first = rows.first
                first.focus()
                first.press("ArrowDown")
                expect(rows.nth(1)).to_be_focused()
                rows.nth(1).press("ArrowUp")
                expect(first).to_be_focused()
                first.press("Enter")
                title = page.locator(".evidence-reader h1")
                expect(title).to_have_text(source.title)
                reader = page.locator("#evidence-reader")
                reader.evaluate("node => node.scrollTop = 620")
                expect(reader).to_have_js_property("scrollTop", 620)
                rows.nth(1).click()
                expect(title).to_have_text("Record 26")
                expect(reader).to_have_js_property("scrollTop", 0)
                page.go_back()
                expect(title).to_have_text(source.title)
                expect(reader).to_have_js_property("scrollTop", 620)

    def test_theme_survives_soft_and_full_visits_and_can_follow_the_system(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.emulate_media(color_scheme="light")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.goto(self.url("core:analysis:index", case_id=self.case.pk))
                picker = page.get_by_role("combobox", name="Theme", exact=True)
                picker.select_option("dark")
                page.locator("#rail-evidence").click()
                expect(page.locator("#evidence-records")).to_be_visible()
                expect(page.locator("html")).to_have_css("color-scheme", "dark")
                page.reload()
                expect(picker).to_have_value("dark")
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator(".rail-menu:not([open]) > summary").press("Enter")
                picker.select_option("light")
                expect(page.locator("html")).to_have_css("color-scheme", "light")
                page.emulate_media(color_scheme="dark")
                expect(page.locator("html")).to_have_css("color-scheme", "light")
                picker.select_option("system")
                expect(page.locator("html")).not_to_have_attribute("data-theme")

    def test_tools_reader_paging_and_history(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.add_init_script("""
                    Object.defineProperty(navigator, "clipboard", {
                      value: {writeText: async text => {window.copied = text;}},
                    });
                """)
                page.goto(self.url("core:analysis:index", case_id=self.case.pk))
                page.evaluate(
                    "window.savedRail = document.querySelector('.app-navigation')"
                )
                page.get_by_role("link", name="Evidence", exact=True).click()
                records = page.locator("#evidence-records")
                expect(records.locator(".evidence-row")).to_have_count(25)
                records.locator(".evidence-row").first.click()
                expect(page.locator(".evidence-reader")).to_be_visible()
                self.assertTrue(
                    page.evaluate(
                        "window.savedRail === document.querySelector('.app-navigation')"
                    )
                )
                reader = page.url
                info = self.open_evidence_panel(page, "info")
                info.get_by_role("button", name="Copy checksum").press("Enter")
                expect(page.locator("[data-evidence-status]")).to_have_text(
                    "Checksum copied."
                )
                self.assertEqual(
                    page.evaluate("window.copied"),
                    info.locator("#evidence-checksum").inner_text(),
                )
                close_info = info.locator(":scope > summary")
                expect(close_info).to_have_accessible_name("Close info")
                close_info.press("Enter")
                expect(close_info).to_have_accessible_name("Info")
                page.locator(".evidence-reader").evaluate(
                    "node => window.readerNode = node"
                )
                page.get_by_role("link", name="Next page", exact=True).click()
                expect(records.locator(".evidence-row")).to_have_count(2)
                self.assertTrue(
                    page.locator(".evidence-reader").evaluate(
                        "node => node === window.readerNode"
                    )
                )
                page.go_back()
                expect(page).to_have_url(reader)
                expect(records.locator(".evidence-row")).to_have_count(25)
                processing = self.url("core:analysis:processing", case_id=self.case.pk)
                with page.expect_request(processing) as request:
                    page.get_by_role("link", name="Processing", exact=True).click()
                self.assertTrue(request.value.is_navigation_request())
                self.assertNotIn("hx-request", request.value.headers)
                expect(
                    page.get_by_role("heading", name="Processing", exact=True, level=1)
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Processing", exact=True)
                ).to_have_attribute("aria-current", "page")
                page.go_back()
                expect(page).to_have_url(reader)
                expect(page.locator(".evidence-reader")).to_be_visible()
                self.assertFalse(
                    page.evaluate(
                        "Object.keys(localStorage).some(k => k.includes('htmx'))"
                    )
                )
                self.capture(page, engine, "reader-after-back")

    def test_account_switch_clears_owner_content_for_a_viewer_of_the_same_case(self):
        viewer = self.make_user("workspace-viewer")
        CaseMembership.objects.create(case=self.case, user=viewer, role="viewer")
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine) as (context, page),
            ):
                self.sign_in(page)
                page.goto(self.url("cases:case_settings", case_id=self.case.pk))
                invitation = page.get_by_role("link", name="Invite collaborator")
                expect(invitation).to_be_visible()
                replacement = context.new_page()
                replacement.goto(self.url("account_logout"))
                replacement.get_by_role("button", name="Sign out", exact=True).click()
                # Finish the native sign-out and its redirect before navigating again.
                expect(
                    replacement.get_by_role("button", name="Sign in", exact=True)
                ).to_be_visible()
                self.sign_in(replacement, viewer)
                page.bring_to_front()
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

                heading = page.get_by_role(
                    "heading", name="Your session or access changed"
                )
                expect(heading).to_be_focused()
                expect(invitation).to_have_count(0)
                expect(page.get_by_text(self.case.name)).to_have_count(0)
                self.capture(page, engine, "private-access-recovery-desktop")
                page.set_viewport_size({"width": 390, "height": 844})
                self.capture(page, engine, "private-access-recovery-mobile")
                page.get_by_role("link", name="All cases", exact=True).click()
                expect(page.get_by_role("link", name=self.case.name)).to_be_visible()

    def test_role_change_discards_the_view_under_the_previous_role(self):
        editor = self.make_user("workspace-editor")
        for engine in self.engines:
            membership = CaseMembership.objects.create(
                case=self.case, user=editor, role="editor"
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, editor)
                case_people = self.url("people:list", case_id=self.case.pk)
                activity = self.url("cases:activity", case_id=self.case.pk)
                # Hold the first activity request across a change of role. A
                # returning tab must also check changes made after that read.
                pending = []

                def hold_activity(route, _request, pending=pending):
                    pending.append(route)

                page.route(activity, hold_activity, times=1)
                with page.expect_request(activity):
                    page.goto(case_people)
                expect(page.get_by_role("link", name="Add person")).to_be_visible()
                initial = pending.pop()
                editor_snapshot = initial.fetch()
                self.assertEqual(editor_snapshot.json()["role"], "editor")
                self.db(
                    CaseMembership.objects.filter(pk=membership.pk).update,
                    role="viewer",
                )
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                initial.fulfill(response=editor_snapshot)
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                expect(page.get_by_role("link", name="Add person")).to_have_count(0)
                expect(page.get_by_text(self.case.name)).to_have_count(0)
                page.goto(case_people)
                expect(page.get_by_role("link", name="Add person")).to_have_count(0)
                expect(
                    page.get_by_role("heading", name="People", exact=True)
                ).to_be_visible()
            self.db(membership.delete)

    def test_back_after_logout_reads_the_private_route_again(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine) as (context, page),
            ):
                self.sign_in(page)
                evidence = self.url("core:evidence:list", case_id=self.case.pk)
                page.goto(evidence)
                private_record = page.get_by_role("link", name="Record 26", exact=True)
                expect(private_record).to_be_visible()
                # Playwright disables the back-forward cache in some engines. Exercise
                # the page-transition listener as well as a real history entry.
                page.evaluate(
                    "window.dispatchEvent(new PageTransitionEvent("
                    "'pagehide', {persisted: true}))"
                )
                expect(private_record).to_be_hidden()
                page.goto(self.url("marketing:home"))
                replacement = context.new_page()
                replacement.goto(self.url("account_logout"))
                replacement.get_by_role("button", name="Sign out", exact=True).click()
                expect(
                    replacement.get_by_role("button", name="Sign in", exact=True)
                ).to_be_visible()
                page.go_back()
                expect(
                    page.get_by_role("button", name="Sign in", exact=True)
                ).to_be_visible()
                expect(private_record).to_have_count(0)

    def test_case_directory_rechecks_the_account_before_reusing_its_query(self):
        viewer = self.make_user("search-viewer")
        CaseMembership.objects.create(case=self.case, user=viewer, role="viewer")
        from cases.views import _case_list_query

        search = self.enterContext(
            patch("cases.views._case_list_query", wraps=_case_list_query)
        )
        url = self.url("cases:case_list") + "?q=synthetic-marker"
        probe = self.url("product_session_check")
        for engine in self.engines:
            with self.browser_page(engine) as (_, page):
                for scenario in ("visible", "restored", "unavailable"):
                    with self.subTest(engine=engine, scenario=scenario):
                        self.authenticate(page)
                        search.reset_mock()
                        page.goto(url)
                        search.assert_called_once()
                        if scenario == "visible":
                            show = (
                                "document.dispatchEvent(new Event('visibilitychange'))"
                            )
                        else:
                            page.evaluate(
                                "window.dispatchEvent(new PageTransitionEvent("
                                "'pagehide', {persisted: true}))"
                            )
                            expect(page.locator("#case-query")).to_be_hidden()
                            show = (
                                "window.dispatchEvent(new PageTransitionEvent("
                                "'pageshow', {persisted: true}))"
                            )
                        if scenario == "unavailable":
                            page.route(
                                probe, lambda route: route.fulfill(status=503), times=1
                            )
                        else:
                            self.authenticate(page, viewer)
                        with page.expect_response(probe) as check:
                            page.evaluate(show)
                        self.assertEqual(
                            check.value.status,
                            503 if scenario == "unavailable" else 204,
                        )
                        self.assertFalse(check.value.request.headers.get("referer"))
                        expect(
                            page.get_by_role(
                                "heading", name="Your session or access changed"
                            )
                        ).to_be_focused()
                        expect(page.locator("#case-query")).to_have_count(0)
                        search.assert_called_once()

    def test_admin_scope_recheck_preserves_a_draft_until_the_role_changes(self):
        editor = self.make_user("workspace-admin-editor")
        editor.is_staff = editor.is_superuser = True
        editor.save(update_fields=("is_staff", "is_superuser"))
        person = Person.objects.create(case=self.case, first_name="Synthetic witness")
        person_url = self.url("admin:people_person_change", object_id=person.pk)
        for engine in self.engines:
            membership = CaseMembership.objects.create(
                case=self.case, user=editor, role="editor"
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, editor)
                page.goto(person_url)
                name = page.get_by_label("First name")
                name.fill("Unsaved draft")
                visibility = "document.dispatchEvent(new Event('visibilitychange'))"
                with page.expect_response(self.url("admin_session_check")) as checked:
                    page.evaluate(visibility)
                self.assertEqual(checked.value.status, 204)
                expect(name).to_have_value("Unsaved draft")
                self.db(
                    CaseMembership.objects.filter(pk=membership.pk).update,
                    role="viewer",
                )
                page.evaluate(visibility)
                heading = page.get_by_role(
                    "heading", name="Your session or access changed"
                )
                expect(heading).to_be_focused()
                expect(name).to_have_count(0)
                expect(page.get_by_text(person.first_name)).to_have_count(0)
            self.db(membership.delete)

    def test_filter_page_edit_and_return_on_desktop_and_mobile(self):
        # Four browser/viewport journeys share a synthetic account and its quota.
        # Search rate limits have dedicated coverage in the Case Search suite.
        self.enterContext(patch("core.case_search.hosted.reserve_interactive_search"))
        sources = [
            ("original", "text", key)
            for key in TextEvidence.objects.filter(case=self.case).values_list(
                "pk", flat=True
            )
        ]
        publish = self.enterContext(indexed(self.case, sources))
        for engine in self.engines:
            for width, height in [(1440, 900), (390, 844)]:
                with (
                    self.subTest(engine=engine, width=width),
                    self.browser_page(engine) as (_, page),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.sign_in(page)
                    page.goto(self.url("core:evidence:list", case_id=self.case.pk))
                    search = page.get_by_role("searchbox", name="Filter evidence")
                    search.fill("Record")
                    page.wait_for_url("**/evidence/?q=Record")
                    page.get_by_role("link", name="Next page", exact=True).click()
                    rows = page.locator("#evidence-records .evidence-row")
                    expect(rows).to_have_count(2)
                    origin = page.url
                    target = rows.last.get_attribute("id")
                    page.locator("#case-search").evaluate(
                        "el => window.previousSearch = el"
                    )
                    rows.last.click()
                    edit = page.get_by_role("link", name="Edit details", exact=True)
                    edit.click()
                    dialog = page.get_by_role("dialog")
                    title = f"Record updated {engine} {width}"
                    dialog.get_by_label("Title", exact=True).fill(title)
                    dialog.get_by_role(
                        "button", name="Save changes", exact=True
                    ).click()
                    expect(dialog).not_to_be_visible()
                    expect(page.locator(".evidence-reader h1")).to_have_text(title)
                    expect(edit).to_be_focused()
                    self.db(publish, sources)
                    page.go_back()
                    expect(page).to_have_url(origin)
                    expect(rows).to_have_count(2)
                    expect(search).to_have_value("Record")
                    expect(page.locator(f"#{target}")).to_be_focused()
                    self.assertTrue(
                        page.locator("#case-search").evaluate(
                            "el => el === window.previousSearch"
                        )
                    )
                    self.capture(page, engine, f"filtered-page-after-edit-{width}")

    def test_processing_pagers_keep_other_history_sections_in_place(self):
        CaseAnalysisBatch.objects.bulk_create(
            [
                CaseAnalysisBatch(
                    case=self.case, requested_by=self.owner, status="complete"
                )
                for _ in range(11)
            ]
        )
        AnalysisRun.objects.bulk_create(
            [
                AnalysisRun(
                    case=self.case,
                    requested_by=self.owner,
                    operation="entities",
                    method_version="1",
                    status="complete",
                )
                for _ in range(26)
            ]
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(
                    self.url("core:analysis:processing", case_id=self.case.pk)
                    + "?history=1&batches_page=1"
                )
                batch = page.locator("#batch-history")
                history = page.locator("#processing-history")
                batch.evaluate("el => window.originalBatch = el")
                history.get_by_role("link", name="Next", exact=True).click()
                expect(history.locator(".pagination")).to_contain_text("Page 2 of 2")
                self.assertTrue(batch.evaluate("el => el === window.originalBatch"))
                history.evaluate("el => window.originalHistory = el")
                batch.get_by_role("link", name="Next", exact=True).click()
                expect(batch.locator(".pagination")).to_contain_text("Page 2 of 2")
                expect(history.locator(".pagination")).to_contain_text("Page 2 of 2")
                self.assertIn("page=2", page.url)
                self.assertIn("batches_page=2", page.url)
                self.assertTrue(history.evaluate("el => el === window.originalHistory"))

    def test_processing_pagers_keep_pending_and_running_pages_independent(self):
        AnalysisRun.objects.bulk_create(
            [
                AnalysisRun(
                    case=self.case,
                    requested_by=self.owner,
                    operation="entities",
                    method_version="1",
                    status=status,
                )
                for status in ("queued", "running")
                for _ in range(11)
            ]
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.url("core:analysis:processing", case_id=self.case.pk))
                pending = page.locator("#pending-heading-checks")
                running = page.locator("#in-progress-heading-checks")
                running.get_by_role("link", name="Next", exact=True).click()
                expect(running.locator(".pagination")).to_contain_text("Page 2 of 2")
                expect(pending.locator(".pagination")).to_contain_text("Page 1 of 2")
                expect(pending.locator(".analysis-history-row")).to_have_count(10)
                with page.expect_response(
                    lambda response: response.ok and "active_page=2" in response.url
                ):
                    pending.get_by_role("link", name="Next", exact=True).click()
                expect(pending.locator(".analysis-history-row")).to_have_count(1)
                expect(running.locator(".analysis-history-row")).to_have_count(1)
                self.assertIn("active_page=2", page.url)
                self.assertIn("running_page=2", page.url)

    def test_timeline_focus_cannot_change_an_unfinished_back_to_case_tools(self):
        for day in (15, 16):
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Collected on day {day}",
                body="Synthetic dated text",
                collected_at=datetime(2026, 11, day, 13, tzinfo=UTC),
            )
        tools = self.url("core:analysis:index", case_id=self.case.pk)
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(tools)
                page.get_by_role("link", name="Chronology", exact=True).click()
                earlier = page.locator(
                    '[data-timeline-day="2026-11-15"] [data-day-records]'
                )
                expect(earlier).to_be_visible()
                date = page.get_by_label("Date", exact=True)
                expect(date).to_have_value("2026-11-16")
                pending = []
                page.route(
                    tools, lambda route, *, seen=pending: seen.append(route), times=1
                )
                with page.expect_request(tools):
                    page.go_back()
                earlier.focus()
                expect(earlier).to_be_focused()
                expect(page).to_have_url(tools)
                expect(date).to_have_value("2026-11-16")
                pending.pop().continue_()
                expect(
                    page.get_by_role("heading", name="Case overview", exact=True)
                ).to_be_visible()
                expect(page).to_have_url(tools)

    def test_forward_cancels_an_unfinished_back_to_a_different_reader(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(self.url("core:evidence:list", case_id=self.case.pk))
                rows = page.locator("#evidence-records .evidence-row")
                rows.first.click()
                reader = page.locator(".evidence-reader h1")
                expect(reader).to_be_visible()
                first_url = page.url
                first_title = reader.inner_text()
                rows.nth(1).click()
                expect(reader).not_to_have_text(first_title)
                current_url = page.url
                current_title = reader.inner_text()
                held = []
                page.route(
                    first_url, lambda route, *, held=held: held.append(route), times=1
                )
                with page.expect_request(first_url):
                    page.go_back()
                page.go_forward()
                expect(page).to_have_url(current_url)
                driver = page.locator("[data-workspace-status]")
                expect(driver).not_to_have_attribute("aria-busy", "true")
                held.pop().continue_()
                expect(reader).to_have_text(current_title)
                expect(page).to_have_url(current_url)

    def test_changed_history_target_without_another_visit_reloads_the_new_url(self):
        tools = self.url("core:analysis:index", case_id=self.case.pk)
        changed = tools + "?page=2"
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(tools)
                page.get_by_role("link", name="Evidence", exact=True).click()
                expect(page.locator("#evidence-records")).to_be_visible()
                held = []
                page.route(
                    tools, lambda route, *, seen=held: seen.append(route), times=1
                )
                with page.expect_request(tools):
                    page.go_back()
                # A direct history rewrite does not fire another popstate event.
                page.evaluate(
                    "url => history.replaceState(history.state, '', url)", changed
                )
                with page.expect_request(changed) as replacement:
                    held.pop().continue_()
                self.assertTrue(replacement.value.is_navigation_request())
                expect(
                    page.get_by_role("heading", name="Case overview", exact=True)
                ).to_be_visible()
                expect(page).to_have_url(changed)

    def test_latest_shell_or_collection_navigation_wins(self):
        match = TextEvidence.objects.get(case=self.case, title="Record 04")
        self.enterContext(indexed(self.case, [("original", "text", match.pk)]))

        def hold_requests(page, url):
            held = []
            page.route(url, lambda route: held.append(route))
            return held

        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                evidence = self.url("core:evidence:list", case_id=self.case.pk)
                tools = self.url("core:analysis:index", case_id=self.case.pk)
                page.goto(evidence)
                rail_requests = hold_requests(page, tools)
                rail = page.get_by_role("link", name="Case overview", exact=True)
                next_link = page.get_by_role("link", name="Next page", exact=True)
                rows = page.locator("#evidence-records .evidence-row")
                driver = page.locator("[data-workspace-status]")
                loading = page.get_by_role("status").filter(has_text="Loading page…")
                with page.expect_request(tools):
                    rail.press("Enter")
                expect(loading).to_be_in_viewport()
                self.capture(page, engine, "loading-page-desktop")
                page.emulate_media(color_scheme="dark")
                page.set_viewport_size({"width": 390, "height": 844})
                expect(loading).to_be_in_viewport()
                self.capture(page, engine, "loading-page-mobile")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(color_scheme="light")
                next_link.click()
                expect(loading).to_have_count(0)
                expect(rows).to_have_count(2)
                page_two = page.url
                rail_requests.pop().continue_()
                expect(driver).not_to_have_attribute("aria-busy", "true")
                expect(page).to_have_url(page_two)
                expect(rows).to_have_count(2)
                page.go_back()
                expect(rows).to_have_count(25)
                page_requests = hold_requests(page, page_two)
                with page.expect_request(page_two):
                    next_link.click()
                with page.expect_request(tools):
                    rail.click()
                expect(loading).to_be_visible()
                page_requests.pop().continue_()
                expect(page.locator("#evidence-records")).not_to_have_attribute(
                    "aria-busy", "true"
                )
                expect(rows).to_have_count(25)
                expect(page).to_have_url(evidence)
                rail_requests.pop().continue_()
                expect(page).to_have_url(tools)
                expect(loading).to_have_count(0)
                page.go_back()
                expect(rows).to_have_count(25)
                with page.expect_request(tools):
                    rail.click()
                evidence_filter = page.get_by_role("searchbox", name="Filter evidence")
                with page.expect_response(
                    lambda response: response.ok and "q=Record+04" in response.url
                ):
                    evidence_filter.fill("Record 04")
                    expect(driver).not_to_have_attribute("aria-busy", "true")
                    rail_requests.pop().continue_()
                expect(rows).to_have_count(1)
                expect(rows).to_contain_text("Record 04")

    def test_empty_people_fill_keeps_shell_focus_and_adds_search(self):
        publish = self.enterContext(indexed(self.case, []))
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.url("people:list", case_id=self.case.pk))
                expect(
                    page.get_by_role("heading", name="No people yet")
                ).to_be_visible()
                page.locator(".app-navigation").evaluate(
                    "el => window.originalRail = el"
                )
                add_person = page.get_by_role("link", name="Add person", exact=True)
                add_person.focus()
                person = self.db(
                    Person.objects.create, case=self.case, first_name="Avery"
                )
                self.db(publish, [("record", "person", person.pk)])
                page.evaluate("document.dispatchEvent(new Event('pandect:refresh'))")
                search = page.get_by_role("searchbox", name="Search people")
                expect(search).to_be_visible()
                expect(add_person).to_be_focused()
                expect(
                    page.get_by_role("link", name="Avery", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Show updated results")
                ).to_be_hidden()
                self.assertTrue(
                    page.locator(".app-navigation").evaluate(
                        "el => el === window.originalRail"
                    )
                )
                search.fill("unmatched")
                expect(
                    page.get_by_role("heading", name="No matching people")
                ).to_be_visible()
                self.db(Person.objects.filter(case=self.case).delete)

    def test_empty_vehicles_wait_for_an_open_edit_and_then_apply_new_results(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.url("vehicle:list", case_id=self.case.pk))
                expect(
                    page.get_by_role("link", name="Import vehicle locations")
                ).to_be_visible()
                add_vehicle = page.get_by_role("link", name="Add vehicle", exact=True)
                add_vehicle.press("Enter")
                dialog = page.get_by_role("dialog", name="Add vehicle")
                make = dialog.get_by_label("Make", exact=True)
                make.fill("Unsaved make")
                vehicle = self.db(
                    Vehicle.objects.create, case=self.case, make="Synthetic"
                )
                page.evaluate("document.dispatchEvent(new Event('pandect:refresh'))")
                expect(page.locator("[data-refresh-results]")).to_be_visible()
                expect(
                    page.locator('[data-collection-kind="vehicles"]')
                ).to_contain_text("No vehicles yet")
                expect(make).to_be_focused()
                expect(make).to_have_value("Unsaved make")
                page.once("dialog", lambda prompt: prompt.accept())
                make.press("Escape")
                expect(add_vehicle).to_be_focused()
                page.get_by_role("link", name="Show updated results").click()
                expect(
                    page.get_by_role("link", name="Synthetic", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("searchbox", name="Search vehicles")
                ).to_be_visible()
                self.db(vehicle.delete)

    def test_workspace_pagination_without_javascript(self):
        self.enterContext(indexed(self.case, []))
        evidence_url = self.url("core:evidence:list", case_id=self.case.pk)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(evidence_url)
                page.get_by_role("link", name="Next page", exact=True).click()
                rows = page.locator("#evidence-records .evidence-row")
                expect(rows).to_have_count(2)
                page.goto(evidence_url + "?type=text&state=all&page=2")
                filters = page.get_by_role("search", name="Evidence list filter")
                filters.get_by_role("searchbox", name="Filter evidence").fill("Record")
                filters.get_by_role("button", name="Submit evidence search").press(
                    "Enter"
                )
                page.wait_for_url("**/evidence/?*q=Record*")
                self.assertEqual(
                    parse_qs(urlsplit(page.url).query),
                    {"q": ["Record"], "type": ["text"], "state": ["all"]},
                )
                filters.get_by_role("link", name="Clear filters", exact=True).press(
                    "Enter"
                )
                expect(page).to_have_url(evidence_url)
                expect(rows).to_have_count(25)
