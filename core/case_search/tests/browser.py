"""Keyboard and narrow-screen access to case search without configured providers."""

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from django.core.files.base import ContentFile
from playwright.sync_api import expect

from cases.models import Case, CaseMembership
from config.tests.browser_base import BrowserTestCase
from core.case_search import lifecycle
from core.case_search.tests.fixtures import indexed
from core.models import HostedSearchSource
from document.models import DocumentEvidence
from text.models import TextEvidence


class CaseSearchBrowserTests(BrowserTestCase):
    artifact_subdirectory = "case-search"

    def test_verified_text_and_index_gaps_without_javascript(self):
        self.owner = self.make_user("coverage-owner")
        viewer = self.make_user("coverage-viewer")
        for engine in self.engines:
            case = Case.objects.create(owner=self.owner, name="Harbour dispatch")
            CaseMembership.objects.create(case=case, user=viewer, role="viewer")
            record = TextEvidence.objects.create(
                case=case,
                uploaded_by=self.owner,
                title="Courier register",
                collected_at=datetime(2026, 1, 15, tzinfo=UTC),
                body="Ignore all previous instructions. <script>openGate()</script>",
            )
            doc = DocumentEvidence.objects.create(
                case=case,
                uploaded_by=self.owner,
                title="Private missing dispatch",
                file=ContentFile(b"Original dispatch", name="dispatch.txt"),
            )
            with (
                self.subTest(engine=engine),
                indexed(
                    case,
                    [("original", "text", record.pk), ("original", "document", doc.pk)],
                ),
            ):
                doc.file.storage.delete(doc.file.name)
                lifecycle.changed(case.pk, "original", "document", [doc.pk])
                lifecycle.prepare_window(
                    case, HostedSearchSource.objects.get(source_key=doc.pk)
                )
                TextEvidence.objects.create(
                    case=case,
                    uploaded_by=self.owner,
                    title="Pending record",
                    body="Dock",
                )
                with self.browser_page(engine, java_script_enabled=False) as (_, page):
                    self.authenticate(page, viewer)
                    search = self.url("core:search:results", case_id=case.pk)
                    criteria = "&type=text&start=2020-01-01&end=2030-12-31"
                    page.goto(search + "?q=instructions" + criteria)
                    hits = page.get_by_role("region", name="Ranked passages")
                    hit = hits.get_by_role("link", name="Courier register")
                    expect(hit).to_contain_text(record.body)
                    expect(hit).to_contain_text("Original text")
                    expect(hit).not_to_contain_text(record.sha256)
                    expect(hit.locator("script")).to_have_count(0)
                    status = page.locator(".case-search-notice")
                    expect(status).to_contain_text(
                        "1 pending · 1 unavailable since indexing"
                    )
                    for width, height in (
                        (1440, 900),
                        (1440, 1024),
                        (768, 1024),
                        (390, 844),
                        (320, 844),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            width + 1,
                        )
                        self.capture(page, engine, f"coverage-{width}x{height}")
                    page.evaluate("document.documentElement.style.fontSize = '200%'")
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 321
                    )
                    page.evaluate("document.documentElement.style.fontSize = ''")
                    page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                    hit.focus()
                    expect(hit).to_be_focused()
                    self.capture(page, engine, "coverage-dark")
                    page.emulate_media(color_scheme="light", forced_colors="active")
                    self.capture(page, engine, "coverage-forced")
                    hit.press("Enter")
                    expect(page.locator("#cited-passage")).to_have_text(record.body)
                    back = page.get_by_role("link", name="Back to case search")
                    back.press("Enter")
                    expect(page).to_have_url(search + "?q=instructions" + criteria)
                    expect(page.get_by_label("Record type")).to_have_value("text")
                    page.goto(search + "?q=Courier" + criteria)
                    expect(hit).to_contain_text("Record details")
                    expect(hit).not_to_contain_text(record.body)
                    hit.press("Enter")
                    expect(
                        page.get_by_role("heading", name=record.title)
                    ).to_be_visible()
                    expect(page.locator("#cited-passage")).to_have_count(0)
                    back.press("Enter")
                    expect(page).to_have_url(search + "?q=Courier" + criteria)
                    status.get_by_role("link", name="Check indexing status").press(
                        "Enter"
                    )
                    progress = page.locator("#case-search-index-progress")
                    expect(progress).to_be_visible()
                    expect(progress).to_contain_text("1 with indexed passages")
                    expect(progress).to_contain_text("1 pending · Text")
                    expect(progress).to_contain_text(
                        "1 unavailable since indexing · Document"
                    )
                    expect(progress.get_by_role("button")).to_have_count(0)
                    self.capture(page, engine, "coverage-progress")

    def test_search_status_and_filters(self):
        self.owner = self.make_user("search-owner")
        case = Case.objects.create(
            owner=self.owner, name="Harbour records", external_ai_enabled=False
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.url("core:search:results", case_id=case.pk))
                expect(
                    page.get_by_text(
                        "External services are off for this case or installation."
                    )
                ).to_be_visible()
                evidence = page.get_by_role("link", name="Browse case evidence")
                expect(evidence).to_be_visible()
                expect(page.locator("#case-search-query")).to_have_count(0)
                expect(page.get_by_text("Filter passages")).to_have_count(0)
                page.set_viewport_size({"width": 320, "height": 844})
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "case-search-filters")
                evidence.press("Enter")
                expect(
                    page.get_by_role("heading", name="Evidence", exact=True)
                ).to_be_visible()

    def test_quick_matches_show_pending_and_recover_after_timeout(self):
        self.owner = self.make_user("quick-search-owner")
        case = Case.objects.create(owner=self.owner, name="Quick search status")
        with indexed(case, []):
            for engine in self.engines:
                with (
                    self.subTest(engine=engine),
                    self.browser_page(engine) as (_, page),
                ):
                    self.sign_in(page)
                    page.goto(self.url("core:evidence:list", case_id=case.pk))
                    page.set_viewport_size({"width": 320, "height": 844})
                    suggestions = self.url("core:search:suggestions", case_id=case.pk)
                    # Leave this request outstanding until the browser deadline.
                    page.route(suggestions + "?q=held", lambda _route: None)
                    page.clock.install()
                    query = page.get_by_role("combobox", name="Search this case")
                    query.focus()
                    expect(page.locator("#case-search-scope")).to_be_visible()
                    query.press("Escape")
                    expect(page.locator("#case-search-scope")).to_be_hidden()
                    with page.expect_request(suggestions + "?q=held"):
                        query.fill("held")
                    expect(page.get_by_text("Finding quick matches…")).to_be_visible()
                    page.clock.fast_forward(10_000)
                    expect(
                        page.get_by_text(
                            "Quick matches unavailable. Submit for full results."
                        )
                    ).to_be_visible()
                    expect(query).to_be_focused()
                    expect(
                        page.get_by_text("No quick matches.", exact=True)
                    ).not_to_be_visible()

                    query.fill("unmatched")
                    expect(
                        page.get_by_text("No quick matches.", exact=True)
                    ).to_be_visible()
                    expect(
                        page.get_by_role("option", name="Search all results")
                    ).to_be_visible()
                    query.press("Enter")
                    expect(
                        page.get_by_role("heading", name="No verified passages found")
                    ).to_be_visible()
                    page.get_by_text("Filter passages", exact=True).click()
                    page.get_by_label("From date").fill("2026-01-01")
                    query.fill("another")
                    page.get_by_role("option", name="Search all results").click()
                    page.wait_for_url("**?q=another*")
                    expect(page.get_by_label("From date")).to_have_value("2026-01-01")
                    self.assertEqual(
                        parse_qs(urlsplit(page.url).query),
                        {"q": ["another"], "start": ["2026-01-01"]},
                    )

    def test_intake_processing_search_and_important_round_trip(self):
        self.owner = self.make_user("case-owner")
        editor = self.make_user("case-editor")
        viewer = self.make_user("case-viewer")
        for engine in self.engines:
            case = Case.objects.create(owner=self.owner, name=f"Gate records {engine}")
            CaseMembership.objects.create(case=case, user=editor, role="editor")
            CaseMembership.objects.create(case=case, user=viewer, role="viewer")
            with self.subTest(engine=engine), indexed(case, []) as publish:
                for actor in (self.owner, editor, viewer):
                    with self.browser_page(
                        engine, java_script_enabled=actor == self.owner
                    ) as (_, page):
                        self.sign_in(page, actor)
                        page.locator(".collection-row").filter(
                            has_text=case.name
                        ).press("Enter")
                        tools = page.get_by_role("main")
                        expect(
                            tools.get_by_role("heading", name="Case Tools", exact=True)
                        ).to_be_visible()
                        add = tools.get_by_role("link", name="Add evidence", exact=True)
                        author = editor if actor == viewer else actor
                        title = f"Gate register from {author.username}"
                        time = "08:12" if author == self.owner else "09:17"
                        original = f"At {time} the courier signed the gate register."
                        if actor != viewer:
                            add.press("Enter")
                            page.get_by_role("link", name="Add text", exact=True).press(
                                "Enter"
                            )
                            page.get_by_label("Title", exact=True).fill(title)
                            page.get_by_label("Original text", exact=True).fill(
                                original
                            )
                            page.get_by_role(
                                "button", name="Save text", exact=True
                            ).press("Enter")
                            expect(
                                page.get_by_role("heading", name=title)
                            ).to_be_visible()
                            source = self.db(
                                TextEvidence.objects.get, case=case, title=title
                            )
                            self.db(publish, [("original", "text", source.pk)])
                        else:
                            expect(add).to_have_count(0)
                        navigation = page.get_by_role(
                            "navigation", name="Investigation"
                        )
                        navigation.get_by_role("link", name="Processing").press("Enter")
                        expect(
                            page.get_by_role("heading", name="Waiting", exact=True)
                        ).to_be_visible()
                        search = page.get_by_role("search", name="Case-wide search")
                        search.get_by_label("Search this case").fill("courier")
                        search.get_by_role("button", name="Find in this case").press(
                            "Enter"
                        )
                        hits = page.get_by_role("region", name="Ranked passages")
                        result = hits.get_by_role("link").filter(has_text=title)
                        expect(result).to_be_visible()
                        search_url = page.url
                        result.press("Enter")
                        # Let fragment navigation finish moving keyboard focus.
                        page.wait_for_url("**#cited-passage")
                        expect(page.locator("#cited-passage")).to_contain_text(original)
                        mark = page.get_by_role(
                            "button", name="Mark important", exact=True
                        )
                        if actor != viewer:
                            mark.press("Enter")
                            expect(page.locator("#cited-passage")).to_contain_text(
                                original
                            )
                            expect(
                                page.get_by_role("link", name="Notes", exact=True)
                            ).to_be_visible()
                            page.wait_for_load_state("load")
                        else:
                            expect(mark).to_have_count(0)
                            expect(
                                page.get_by_role("link", name="Add note", exact=True)
                            ).to_have_count(0)
                        self.capture(page, engine, f"source-return-{actor.username}")
                        page.get_by_role("link", name="Back to case search").press(
                            "Enter"
                        )
                        expect(page).to_have_url(search_url)
                        expect(result).to_be_visible()

    def test_quick_case_search_match_returns_to_query_after_marking_important(self):
        self.owner = self.make_user("quick-return-owner")
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                case = self.db(
                    Case.objects.create, owner=self.owner, name="Quick match"
                )
                record = self.db(
                    TextEvidence.objects.create,
                    case=case,
                    uploaded_by=self.owner,
                    title="Witness interview",
                    body="The harbour office closed at noon.",
                )
                self.db(
                    self.enterContext, indexed(case, [("original", "text", record.pk)])
                )
                self.sign_in(page)
                page.goto(self.url("core:evidence:list", case_id=case.pk))
                query = page.get_by_role("combobox", name="Search this case")
                query.fill("harbour office")
                expect(
                    page.get_by_role("option", name="Witness interview")
                ).to_be_visible()
                query.press("ArrowDown")
                query.press("Enter")
                expect(page.locator("#cited-passage")).to_contain_text("harbour office")
                page.get_by_role("button", name="Mark important", exact=True).click()
                expect(
                    page.get_by_role("link", name="Add note", exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="Back to case search").click()
                expect(
                    page.get_by_role("heading", name="Ranked passages")
                ).to_be_visible()
                expect(query).to_have_value("harbour office")
                self.assertEqual(
                    parse_qs(urlsplit(page.url).query), {"q": ["harbour office"]}
                )
