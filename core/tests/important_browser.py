"""Synthetic Important journey with ordinary navigation and forms."""

import re
from urllib.parse import parse_qs, urlsplit

from django.utils import timezone
from playwright.sync_api import expect

from cases.models import Case, CaseMembership
from config.tests.browser_base import BrowserTestCase
from core.analysis.navigation import finding_url
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.case_search.tests.fixtures import indexed
from core.models import ImportantItem
from text.models import TextEvidence


class ImportantBrowserTests(BrowserTestCase):
    artifact_subdirectory = "important-browser"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("owner")
        self.viewer = self.make_user("viewer")

    def _make_case(self, name):
        case = Case.objects.create(owner=self.owner, name=name)
        CaseMembership.objects.create(case=case, user=self.viewer)
        source = TextEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Harbour correspondence",
            body="Send to first@example.test or second@example.test.",
        )
        run, _ = start_run(
            self.owner, case.pk, "entities", [{"kind": "text", "id": source.pk}]
        )
        process_run(run.pk)
        return case, source, run

    def _fill_first_page(self, case):
        items = [
            TextEvidence.objects.create(
                case=case,
                title=f"Supplemental evidence {number}",
                body="Synthetic supporting material",
                uploaded_by=self.owner,
            )
            for number in range(25)
        ]
        ImportantItem.objects.bulk_create(
            [
                ImportantItem(
                    case=case,
                    evidence_kind="text",
                    evidence_id=item.pk,
                    marked_by=self.owner,
                    marked_at=timezone.now(),
                )
                for item in items
            ]
        )

    def _assert_reflow(self, page):
        self.assertLessEqual(
            page.evaluate("document.documentElement.scrollWidth"),
            page.evaluate("document.documentElement.clientWidth") + 1,
        )

    def test_evidence_actions_retain_live_filters(self):
        for engine in self.engines:
            with self.subTest(engine=engine):
                case, source, _ = self._make_case(f"Evidence filter case ({engine})")
                with indexed(case, [("original", "text", source.pk)]):
                    self._walk_through_evidence_filters(engine, case, source)

    def _walk_through_evidence_filters(self, engine, case, source):
        detail = self.url(
            "core:evidence:detail", case_id=case.pk, kind="text", evidence_id=source.pk
        )
        filters = {"type": ["text"], "state": ["all"]}
        note = "Review the correspondence together with its attachment."
        with self.browser_page(engine) as (_, page):
            self.sign_in(page)
            page.goto(f"{detail}?type=text&state=all")
            search = page.get_by_role("searchbox", name="Filter evidence")
            search.fill("Harbour")
            expect(page).to_have_url(re.compile(r"[?&]q=Harbour(?:[&#]|$)"))
            page.get_by_role("navigation", name="Evidence actions").get_by_role(
                "button", name="Mark important", exact=True
            ).press("Enter")
            notes = page.get_by_role("link", name="Notes", exact=True)
            expect(notes).to_be_visible()
            self.assertEqual(
                parse_qs(urlsplit(page.url).query), filters | {"q": ["Harbour"]}
            )

            search.fill("correspondence")
            expect(page).to_have_url(re.compile(r"[?&]q=correspondence(?:[&#]|$)"))
            notes.press("Enter")
            page.get_by_role("textbox", name="Note", exact=True).fill(note)
            page.get_by_role("button", name="Add note", exact=True).press("Enter")
            expect(page.get_by_text(note, exact=True)).to_be_visible()
            page.get_by_role("link", name="Open source", exact=True).press("Enter")
            expect(
                page.get_by_role("heading", name=source.title, exact=True)
            ).to_be_visible()
            self.assertEqual(
                parse_qs(urlsplit(page.url).query), filters | {"q": ["correspondence"]}
            )
            expect(
                page.get_by_role("link", name="Notes · 1", exact=True)
            ).to_be_visible()

            search.fill("")
            expect(page).not_to_have_url(re.compile(r"[?&]q="))
            self.open_evidence_panel(page, "more")
            page.get_by_role("button", name="Remove from Important", exact=True).press(
                "Enter"
            )
            expect(
                page.get_by_text("Removed from Important.", exact=True)
            ).to_be_visible()
            self.assertEqual(
                parse_qs(urlsplit(page.url).query, keep_blank_values=True), filters
            )

    def test_matching_marks_keep_source_labels_through_a_quick_note_and_packet_handoff(
        self,
    ):
        for engine in self.engines:
            case, source, run = self._make_case(f"Source labels {engine}")
            second = TextEvidence.objects.create(
                case=case,
                uploaded_by=self.owner,
                title="Gate log",
                body="Check with first@example.test before collection.",
            )
            other, _ = start_run(
                self.owner, case.pk, "entities", [{"kind": "text", "id": second.pk}]
            )
            process_run(other.pk)
            for check in (run, other):
                ImportantItem.objects.create(
                    case=case,
                    finding_result=check.result,
                    item_index=0,
                    marked_by=self.owner,
                    marked_at=timezone.now(),
                )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(self.url("core:important:list", case_id=case.pk))
                count = page.get_by_text("2 marked findings · 0 marked originals")
                expect(count).to_be_visible()
                expect(
                    page.get_by_role(
                        "link", name="Notes · 0 for first@example.test · From Gate log"
                    )
                ).to_be_visible()
                trigger = page.get_by_role(
                    "link",
                    name=f"Add note for first@example.test · From {source.title}",
                )
                self.capture(page, engine, "important-source-labels")
                page.set_viewport_size({"width": 390, "height": 844})
                trigger.press("Enter")
                dialog = page.get_by_role("dialog", name="Add note")
                expect(dialog).to_contain_text(f"From {source.title}")
                expect(dialog).not_to_contain_text("Gate log")
                field = dialog.get_by_role("textbox", name="Note")
                expect(field).to_be_focused()
                self.capture(page, engine, "important-source-dialog")
                field.fill("Confirm the proposed time with the sender.")
                dialog.get_by_role("button", name="Add note").press("Enter")
                expect(trigger).to_be_focused()
                expect(
                    page.get_by_role(
                        "link",
                        name=re.compile(
                            r"^Notes · 1 for first@example\.test · From "
                            r"Harbour correspondence"
                        ),
                    )
                ).to_be_visible()
                page.get_by_role(
                    "link", name="Prepare packet from important evidence"
                ).press("Enter")
                expect(count).to_be_visible()
                expect(
                    page.get_by_text(
                        "No active originals are marked Important.", exact=False
                    )
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Review cited originals")
                ).to_be_visible()
                expect(page.locator("input[name=source]")).to_have_count(0)
                self._assert_reflow(page)
                self.capture(page, engine, "packet-no-marked-originals")

    def test_mark_note_reopen_and_return_without_javascript(self):
        for engine in self.engines:
            with self.subTest(engine=engine):
                case, source, run = self._make_case(f"Harbour case ({engine})")
                self._walk_through_important(engine, case, source, run)

    def _walk_through_important(self, engine, case, source, run):
        note = "Check the correspondence against the second address."
        with self.browser_page(engine, java_script_enabled=False) as (_, page):
            self.sign_in(page)
            page.goto(
                self.url(
                    "core:evidence:detail",
                    case_id=case.pk,
                    kind="text",
                    evidence_id=source.pk,
                )
            )
            actions = page.get_by_role("navigation", name="Evidence actions")
            mark = actions.get_by_role("button", name="Mark important", exact=True)
            for width, height in (
                (1440, 900),
                (1440, 1024),
                (768, 1024),
                (390, 844),
                (320, 844),
            ):
                page.set_viewport_size({"width": width, "height": height})
                self._assert_reflow(page)
                expect(mark).to_be_visible()
                if width in (1440, 390) and height != 1024:
                    self.capture(page, engine, f"mark-evidence-{width}x{height}")
            page.set_viewport_size({"width": 1440, "height": 900})
            mark.press("Enter")
            notes = actions.get_by_role("link", name="Notes", exact=True)
            expect(notes).to_be_visible()
            page.goto(self.live_server_url + finding_url(case.pk, run.pk, 1))
            finding = page.locator("#finding-2")
            finding.get_by_role("button", name="Mark important", exact=True).press(
                "Enter"
            )
            expect(
                finding.get_by_role("button", name="Remove from Important", exact=True)
            ).to_be_visible()
            self.db(self._fill_first_page, case)

            page.goto(self.url("core:analysis:index", case_id=case.pk))
            page.get_by_role("navigation", name="Case destinations").get_by_role(
                "link", name="Important items", exact=True
            ).press("Enter")
            expect(
                page.get_by_role("heading", name="Important items", exact=True)
            ).to_be_visible()
            next_page = page.get_by_role("link", name="Next", exact=True)
            next_box = next_page.bounding_box()
            self.assertGreaterEqual(next_box["width"], 44)
            self.assertGreaterEqual(next_box["height"], 44)
            next_page.press("Enter")
            expect(page).to_have_url(re.compile(r"[?&]page=2"))
            previous_box = page.get_by_role(
                "link", name="Previous", exact=True
            ).bounding_box()
            self.assertGreaterEqual(previous_box["width"], 44)
            self.assertGreaterEqual(previous_box["height"], 44)
            finding_id = self.db(
                lambda: (
                    ImportantItem.objects.get(finding_result__run=run, item_index=1).pk
                )
            )
            finding_row = page.locator(f"#important-{finding_id}")
            finding_link = finding_row.locator(f'a[href*="{run.pk}"]')
            expect(finding_link).to_have_count(1)
            finding_link.press("Enter")
            expect(page.locator("#finding-2")).to_be_visible()
            self.assertEqual(parse_qs(urlsplit(page.url).query)["finding"], ["2"])
            page.get_by_role("link", name="Back to Important items", exact=True).press(
                "Enter"
            )
            expect(page).to_have_url(re.compile(rf"[?&]page=2#important-{finding_id}$"))
            source_id = self.db(
                lambda: ImportantItem.objects.get(case=case, evidence_id=source.pk).pk
            )
            page.locator(f"#important-{source_id}").get_by_role(
                "link", name=source.title, exact=True
            ).press("Enter")
            expect(
                page.get_by_role("heading", name=source.title, exact=True)
            ).to_be_visible()
            page.get_by_role("link", name="Back to Important items", exact=True).press(
                "Enter"
            )
            expect(page).to_have_url(re.compile(rf"[?&]page=2#important-{source_id}$"))

            for width, height in (
                (1440, 900),
                (1440, 1024),
                (768, 1024),
                (390, 844),
                (320, 844),
            ):
                page.set_viewport_size({"width": width, "height": height})
                self._assert_reflow(page)
                self.capture(page, engine, f"important-{width}-{height}")
            page.set_viewport_size({"width": 1440, "height": 900})
            page.evaluate("document.documentElement.style.fontSize = '200%'")
            self._assert_reflow(page)
            page.evaluate("document.documentElement.style.removeProperty('font-size')")
            page.set_viewport_size({"width": 390, "height": 844})
            finding_notes = finding_row.get_by_role(
                "link", name=re.compile(r"^Notes · \d+ for ")
            )
            finding_notes.press("Enter")
            note_field = page.get_by_role("textbox", name="Note", exact=True)
            note_field.focus()
            expect(note_field).to_be_focused()
            note_field.fill(note)
            page.get_by_role("button", name="Add note", exact=True).press("Enter")
            expect(page.get_by_text(note, exact=True)).to_be_visible()
            self._assert_reflow(page)
            self.capture(page, engine, "important-notes-mobile")
            page.emulate_media(color_scheme="dark", reduced_motion="reduce")
            self.capture(page, engine, "important-notes-dark")
            if engine == "chromium":
                page.emulate_media(forced_colors="active")
                self.capture(page, engine, "important-notes-forced-colors")
            notes_url = page.url

        with self.browser_page(engine, java_script_enabled=False) as (_, page):
            self.sign_in(page, self.viewer)
            page.goto(notes_url)
            expect(page.get_by_text(note, exact=True)).to_be_visible()
            expect(
                page.get_by_role("button", name="Add note", exact=True)
            ).to_have_count(0)

    def test_working_set_keyboard_journey(self):
        for engine in self.engines:
            case, source, run = self._make_case(f"Reading list {engine}")
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page)
                page.goto(self.url("core:analysis:index", case_id=case.pk))
                page.get_by_role("link", name="Working sets", exact=True).press("Enter")
                page.get_by_label("Working set name").fill("Harbour access")
                page.get_by_role("button", name="Create working set").press("Enter")
                expect(
                    page.get_by_role("heading", name="Harbour access")
                ).to_be_visible()
                page.get_by_role("link", name="Browse evidence", exact=True).press(
                    "Enter"
                )
                page.get_by_role("link", name=source.title, exact=True).first.press(
                    "Enter"
                )
                self.open_evidence_panel(page, "more")
                page.get_by_role("link", name="Add to working set").press("Enter")
                page.get_by_role("button", name="Add to Harbour access").press("Enter")
                expect(page.get_by_text("Added to working set.")).to_be_visible()
                page.goto(self.live_server_url + finding_url(case.pk, run.pk, 0))
                page.get_by_role("link", name="Add to working set").press("Enter")
                page.get_by_role("button", name="Add to Harbour access").press("Enter")
                page.get_by_role("button", name="Move item 2 up").press("Enter")
                expect(page.get_by_text("Order saved.")).to_be_visible()
                page.get_by_role("link", name="Back to working sets").press("Enter")
                page.get_by_role("link", name="Harbour access").press("Enter")
                members = page.get_by_role(
                    "list", name="Working set members"
                ).get_by_role("listitem")
                expect(members).to_have_count(2)
                expect(
                    members.nth(1).get_by_role("link", name=source.title)
                ).to_be_visible()
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    self.assert_viewport_reflow(page, engine, f"working-set-{theme}")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "working-set-forced-colors")
                for i in (0, 1):
                    members.nth(i).get_by_role("link").first.press("Enter")
                    page.get_by_role(
                        "link", name="Back to working set", exact=True
                    ).press("Enter")
                    expect(members).to_have_count(2)
                page.get_by_role("button", name="Remove item 1 from set").press("Enter")
                expect(members).to_have_count(1)
                page.locator("summary", has_text="Remove working set").press("Enter")
                page.get_by_role(
                    "checkbox", name=re.compile("Remove .*Harbour access")
                ).press("Space")
                page.get_by_role("button", name="Remove working set").press("Enter")
                expect(page.get_by_text("No working sets yet.")).to_be_visible()
