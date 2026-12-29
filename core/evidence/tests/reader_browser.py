"""Explicit Playwright journeys for evidence reader."""

import json
import re
import sys
from contextlib import nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from playwright.sync_api import expect

from cases.models import Case, CaseMembership
from config.tests.browser_artifacts import capture_png
from config.tests.browser_base import CaseBrowserTestCase
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.tests.testing import wav_bytes
from core.case_search.tests.fixtures import indexed
from document.models import DocumentEvidence
from geo.models import (
    LocationEvidence,
)
from image.models import ImageEvidence
from people.models import Person
from phone.models import CallEvidenceAttachment, PhoneCallEvidence, TextMessageEvidence
from text.models import TextEvidence


class EvidenceReaderBrowserTests(CaseBrowserTestCase):
    def assert_filter_focus(self, field):
        expect(field).to_be_focused()
        expect(field).to_be_in_viewport(ratio=1)
        # Leave room for the 3px focus ring and its 2px offset, including
        # when the menu scrolls independently at enlarged text sizes.
        edges = field.evaluate("""field => {
            const panel = field
                .closest(".evidence-filter-panel, .evidence-list-toolbar")
                .getBoundingClientRect();
            const box = field.getBoundingClientRect();
            return [box.left - Math.max(0, panel.left),
                    Math.min(innerWidth, panel.right) - box.right,
                    box.top - Math.max(0, panel.top),
                    Math.min(innerHeight, panel.bottom) - box.bottom];
        }""")
        self.assertGreaterEqual(min(edges), 5, edges)

    def test_filters_stay_inside_the_collection_with_and_without_hosted_search(self):
        record = self.make_text_record()
        for engine in self.engines:
            tab = (
                "Alt+Tab" if engine == "webkit" and sys.platform == "darwin" else "Tab"
            )
            for hosted in (False, True):
                with (
                    self.subTest(engine=engine, hosted=hosted),
                    indexed(self.case, []) if hosted else nullcontext(),
                    self.browser_page(engine) as (_, page),
                ):
                    self.authenticate(page)
                    page.set_viewport_size({"width": 1212, "height": 799})
                    url = self.evidence_url(record) + "?passage=0-9#cited-passage"
                    page.goto(url)
                    toolbar = page.locator(".evidence-list-toolbar")
                    local = toolbar.get_by_role(
                        "searchbox", name="Filter evidence", exact=True
                    )
                    expect(local).to_be_visible()
                    local.focus()
                    expect(
                        toolbar.get_by_text("This search stays local.", exact=False)
                    ).to_be_visible()
                    header = page.get_by_role("search", name="Case-wide search")
                    expect(
                        header.get_by_role(
                            "combobox", name="Search this case", exact=True
                        )
                    ).to_be_visible()
                    expect(
                        header.get_by_role("checkbox", name="Local only")
                    ).to_have_count(int(hosted))
                    toggle = toolbar.locator(".evidence-filters > summary")
                    toggle.press("Enter")
                    panel = toolbar.locator(".evidence-filter-panel")
                    expect(panel).to_be_visible()
                    for width, height in ((1440, 900), (1440, 1024), (1212, 799)):
                        page.set_viewport_size({"width": width, "height": height})
                        box = toolbar.bounding_box()
                        menu = panel.bounding_box()
                        self.assertGreaterEqual(menu["x"], box["x"])
                        self.assertLessEqual(
                            menu["x"] + menu["width"], box["x"] + box["width"]
                        )
                    evidence_type = toolbar.get_by_label("Evidence type", exact=True)
                    apply = toolbar.get_by_role("button", name="Apply filters")
                    controls = (
                        evidence_type,
                        toolbar.get_by_label("Related person", exact=True),
                        toolbar.get_by_label("State", exact=True),
                        apply,
                    )
                    for control in controls:
                        page.keyboard.press(tab)
                        self.assert_filter_focus(control)
                    self.capture(page, engine, f"reader-filters-hosted-{hosted}")
                    evidence_type.select_option("text")
                    apply.click()
                    expect(page).to_have_url(re.compile(r"[?&]type=text(&|$)"))
                    expect(page.locator("#evidence-reader h1")).to_have_text(
                        record.title
                    )
                    mark = page.locator("mark#cited-passage")
                    expect(mark).to_have_text("Synthetic")
                    expect(panel).to_be_hidden()
                    expect(
                        toolbar.locator(".applied-evidence-filters")
                    ).to_contain_text("Text")
                    clear = toolbar.get_by_role("link", name="Clear filters")
                    clear.focus()
                    self.assert_filter_focus(clear)
                    clear.press("Enter")
                    expect(page).to_have_url(url)
                    expect(mark).to_have_text("Synthetic")
                    page.goto(self.url("core:evidence:list", case_id=self.case.pk))
                    page.set_viewport_size({"width": 390, "height": 844})
                    # Start keyboard traversal from the disclosure itself.
                    # A pointer click can leave WebKit's tab order on the summary.
                    toggle.press("Enter")
                    expect(panel).to_be_visible()
                    for width in (390, 320):
                        page.set_viewport_size({"width": width, "height": 844})
                        menu = panel.bounding_box()
                        self.assertGreaterEqual(menu["x"], 0)
                        self.assertLessEqual(menu["x"] + menu["width"], width)
                        expect(apply).to_be_in_viewport(ratio=1)
                    toggle.click()
                    expect(panel).to_be_hidden()
                    page.evaluate("document.documentElement.style.fontSize = '200%'")
                    label = toolbar.locator(
                        'label[for="evidence-query"]'
                    ).bounding_box()
                    box = local.bounding_box()
                    self.assertLessEqual(label["y"] + label["height"], box["y"])
                    local.focus()
                    page.keyboard.press(tab)
                    expect(
                        toolbar.get_by_role("button", name="Submit evidence search")
                    ).to_be_focused()
                    page.keyboard.press(tab)
                    expect(toggle).to_be_focused()
                    page.keyboard.press("Enter")
                    expect(panel).to_be_visible()
                    for control in controls:
                        page.keyboard.press(tab)
                        self.assert_filter_focus(control)
                    self.assertLessEqual(
                        panel.evaluate("el => el.scrollWidth - el.clientWidth"), 1
                    )
                    self.capture(page, engine, f"reader-filters-large-text-{hosted}")
                    toggle.click()
                    expect(panel).to_be_hidden()

    def test_evidence_disclosures_preserve_keyboard_and_error_recovery(self):
        self.make_text_record()
        self.case.description += " Historical case context." * 8
        self.case.save(update_fields=["description"])
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("core:evidence:list", case_id=self.case.pk))
                page.set_viewport_size({"width": 390, "height": 844})
                navigation = page.get_by_role("navigation", name="Investigation")
                expect(navigation).to_have_count(1)
                expect(
                    navigation.get_by_role("link", name="Evidence", exact=True)
                ).to_have_attribute("aria-current", "page")
                tools_link = navigation.get_by_role(
                    "link", name="Case overview", exact=True
                )
                tools_link.focus()
                tools_link.press("Enter")
                expect(
                    page.get_by_role("heading", name="Case overview", exact=True)
                ).to_be_visible()
                menu = page.locator(".rail-menu > summary")
                menu.press("Enter")
                explore = page.get_by_role("navigation", name="Case destinations")
                expect(
                    explore.get_by_role("link", name="Trips", exact=True)
                ).to_be_visible()
                menu.press("Enter")
                case_details = page.get_by_role("region", name="Case details")
                expect(case_details).to_have_count(1)
                expect(
                    case_details.locator("#case-description").get_by_text(
                        self.case.description, exact=True
                    )
                ).to_be_visible()
                expect(
                    case_details.get_by_text(self.owner.username, exact=True)
                ).to_be_visible()
                expect(case_details.locator("time")).to_have_count(2)
                expect(case_details.locator("input, textarea")).to_have_count(0)
                self.capture(page, engine, "case-tools-390x844")
                page.get_by_role("navigation", name="Investigation").get_by_role(
                    "link", name="Evidence", exact=True
                ).press("Enter")
                breakdown = page.locator(".evidence-breakdown > summary")
                breakdown.press("Enter")
                overview = page.get_by_role("region", name="Active evidence by type")
                expect(overview).to_be_visible()
                expect(overview.locator("dt")).to_have_count(10)
                expect(
                    overview.locator("dd").filter(has_text="0").first
                ).to_be_visible()
                expect(page.locator(".evidence-row").first).to_be_in_viewport()
                self.capture(page, engine, "evidence-counts-390x844")
                query_field = page.locator(".evidence-filters > summary")
                panel = overview.bounding_box()
                self.assertLessEqual(
                    panel["y"] + panel["height"], query_field.bounding_box()["y"]
                )
                breakdown.press("Enter")
                summary = page.locator(".evidence-filters > summary")
                state = page.get_by_label("State", exact=True)
                expect(state).to_be_hidden()
                summary.press("Enter")
                expect(state).to_be_visible()
                state.select_option("all")
                summary.press("Enter")
                expect(state).to_be_hidden()

                page.set_viewport_size({"width": 768, "height": 1024})
                expect(summary).to_be_hidden()
                expect(state).to_be_visible()
                page.set_viewport_size({"width": 1440, "height": 900})
                expect(
                    page.get_by_role("navigation", name="Investigation").get_by_role(
                        "link", name="Case overview", exact=True
                    )
                ).to_be_visible()
                expect(summary).to_be_hidden()
                expect(page.get_by_label("Evidence type", exact=True)).to_be_visible()
                expect(page.get_by_label("Related person", exact=True)).to_be_visible()
                expect(state).to_have_value("all")
                page.get_by_role("button", name="Apply filters", exact=True).click()
                breakdown.press("Enter")
                expect(
                    page.get_by_role("region", name="All evidence by type")
                ).to_be_visible()
                self.assertIn("state=all", page.url)
                expect(state).to_have_value("all")
                page.locator(".evidence-row").first.click()
                expect(page.locator("#evidence-reader")).to_be_visible()
                self.assertIn("state=all", page.url)
                expect(summary).to_be_visible()
                expect(state).to_be_hidden()
                expect(page.locator(".applied-evidence-filters")).to_contain_text(
                    "Active and archived"
                )
                summary.press("Enter")
                expect(state).to_be_visible()
                expect(state).to_have_value("all")
                summary.press("Enter")
                expect(state).to_be_hidden()
                expect(page.locator(".evidence-list-pane")).to_be_visible()
                page.evaluate("document.documentElement.style.zoom = '4'")
                expect(page.locator(".evidence-list-pane")).to_be_hidden()
                expect(page.locator("#evidence-reader")).to_be_visible()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"),
                    page.evaluate("document.documentElement.clientWidth") + 1,
                )

                page.goto(
                    self.url("core:evidence:create", case_id=self.case.pk)
                    + "?kind=text"
                )
                extra = page.locator("[data-additional-evidence-details]")
                expect(page.get_by_label("Description", exact=True)).to_have_count(0)
                expect(page.get_by_label("Source", exact=True)).to_be_hidden()
                expect(page.get_by_label("Source URL", exact=True)).to_be_hidden()
                summary = extra.locator("summary")
                summary.focus()
                summary.press("Enter")
                expect(page.get_by_label("Source URL", exact=True)).to_be_visible()
                page.get_by_label("Source description", exact=True).fill(
                    "Synthetic source context"
                )
                page.get_by_label("Source", exact=True).fill("Synthetic archive")
                page.get_by_label("Title", exact=True).fill(
                    f"Disclosure source {engine}"
                )
                page.get_by_label("Original text", exact=True).fill(
                    f"Synthetic original {engine}"
                )
                page.get_by_label("Source URL", exact=True).fill("invalid-url")
                # Exercise server recovery even when browser URL validation is bypassed.
                page.locator("#evidence-create-form").evaluate(
                    "form => form.noValidate = true"
                )
                page.get_by_role("button", name="Save text", exact=True).click()
                expect(page.locator(".error-summary")).to_be_visible()
                expect(extra).to_have_attribute("open", "")
                expect(
                    page.get_by_label("Source description", exact=True)
                ).to_have_value("Synthetic source context")
                expect(page.get_by_label("Source", exact=True)).to_have_value(
                    "Synthetic archive"
                )
                expect(page.get_by_label("Source URL", exact=True)).to_have_value(
                    "invalid-url"
                )
                page.get_by_label("Source URL", exact=True).fill(
                    "https://example.com/source"
                )
                page.get_by_role("button", name="Save text", exact=True).click()
                expect(page.locator(".original-text")).to_have_text(
                    f"Synthetic original {engine}"
                )
                expect(page.locator(".evidence-info-panel")).to_be_hidden()
                expect(page.get_by_text("Added by", exact=True)).to_be_hidden()
                expect(
                    page.get_by_role("heading", name="Findings", exact=True)
                ).to_be_visible()
                expect(page.get_by_role("link", name="Jump to findings")).to_have_count(
                    0
                )
                expect(
                    page.get_by_text("Preparing checks…", exact=True)
                ).to_be_visible()
                follow = page.get_by_role("link", name="Follow evidence analysis")
                batch = parse_qs(urlsplit(follow.get_attribute("href")).query)["batch"][
                    0
                ]
                self.assertEqual(
                    self.db(prepare_case_analysis_batch, batch), "complete"
                )
                page.reload()
                expect(page.get_by_text("Checking…", exact=True)).to_be_visible()
                info = self.open_evidence_panel(page, "info")
                expect(page.get_by_text("Record history", exact=True)).to_be_visible()
                expect(page.get_by_text("Added by", exact=True)).to_be_visible()
                info.get_by_role("link", name="Analysis history", exact=True).click()
                expect(
                    page.get_by_role(
                        "link",
                        name=re.compile(r"Extract identifiers and dates.*Queued"),
                    )
                ).to_be_visible()
                self.capture(page, engine, "automatic-analysis-1440x900")
                page.set_viewport_size({"width": 390, "height": 844})
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 391
                )
                self.capture(page, engine, "automatic-analysis-390x844")
                page.set_viewport_size({"width": 1440, "height": 900})
                self.open_evidence_panel(page, "info")
                expect(
                    page.get_by_text("Synthetic source context", exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="Edit details", exact=True).click()
                expect(extra).to_have_attribute("open", "")
                expect(page.get_by_label("Source URL", exact=True)).to_have_value(
                    "https://example.com/source"
                )

    def test_opening_a_finding_source_waits_for_the_split_view(self):
        from core.analysis.services import start_run
        from core.analysis.worker import process_run

        record = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Earliest interview",
            body="Contact sample@example.test.",
        )
        for number in range(24):
            self.make_text_record(f"Source {number}")
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "entities",
            [{"kind": "text", "id": str(record.pk)}],
        )
        process_run(run.pk)
        pending = []
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(self.url("core:analysis:browse", case_id=self.case.pk))
                # Withhold the stylesheet until the workspace has replaced the list.
                stylesheet = "**/*workspace*.css*"
                page.route(stylesheet, lambda route: pending.append(route), times=1)
                with page.expect_request(stylesheet):
                    page.locator(".analysis-finding-rows small a").press("Enter")
                selected = page.locator('.evidence-row[aria-current="true"]')
                expect(selected).to_have_text(record.title)
                pending.pop().continue_()
                expect(selected).to_be_in_viewport()

    def test_selected_original_when_results_styles_arrive_last(self):
        record = self.make_text_record("Earliest receipt")
        for number in range(24):
            self.make_text_record(f"Source {number}")
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                # The workspace sheet can arrive before the reader styles.
                pending = []
                results = "**/*analysis-results*.css*"
                page.route(results, pending.append, times=1)
                with (
                    page.expect_request(results),
                    page.expect_response("**/*workspace*.css*") as workspace,
                ):
                    page.goto(self.evidence_url(record), wait_until="commit")
                workspace.value.finished()
                selected = page.locator('.evidence-row[aria-current="true"]')
                expect(selected).to_have_text(record.title)
                pending.pop().continue_()
                page.wait_for_load_state("load")
                expect(selected).to_be_in_viewport()

    def test_evidence_table_metadata_and_responsive_navigation(self):
        sender = Person.objects.create(case=self.case, first_name="Jordan Smith")
        DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Delivery receipt",
            file=SimpleUploadedFile("delivery-receipt.txt", b"Synthetic receipt"),
            collected_at=datetime(2026, 11, 16, 17, 24, 40, tzinfo=UTC),
        )
        LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="West loading bay",
            address="14 Alder Lane",
            observed_at=datetime(2026, 11, 17, 14, 2, 16, tzinfo=UTC),
        )
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Imported message · row 12",
            sender=sender,
            recipient=sender,
            body="Meet at the harbour.\nBring the file.",
            occurred_at=datetime(2026, 11, 16, 14, 30, tzinfo=UTC),
        )
        excerpt = "Meet at the harbour. Bring the file."
        message_time = "16 Nov 2026, 09:30:00 EST"
        reader_label = f"{excerpt} · Jordan Smith · {message_time}"
        list_url = self.url("core:evidence:list", case_id=self.case.pk)
        detail_url = self.url(
            "core:evidence:detail",
            case_id=self.case.pk,
            kind="text-message",
            evidence_id=message.pk,
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (context, page),
            ):
                self.sign_in(page)
                context.add_cookies(
                    [
                        {
                            "name": "pandect_timezone",
                            "value": "America/Toronto",
                            "url": list_url,
                        }
                    ]
                )
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    page.goto(list_url)
                    table = page.get_by_role("table", name="Evidence", exact=True)
                    row = table.get_by_role("row").filter(has_text=excerpt)
                    link = row.get_by_role("link", name=excerpt, exact=True)
                    expect(
                        row.get_by_role("cell", name="Sender Jordan Smith", exact=True)
                    ).to_be_visible()
                    expect(row.get_by_text(message_time, exact=True)).to_be_visible()
                    if width == 1440:
                        expect(table.get_by_role("columnheader")).to_have_text(
                            ["Evidence", "Type", "Details", "Date and time"]
                        )
                        receipt = table.get_by_role("row").filter(
                            has_text="Delivery receipt"
                        )
                        expect(
                            receipt.get_by_text("Collected", exact=True)
                        ).to_be_visible()
                        expect(
                            receipt.get_by_text("delivery-receipt.txt")
                        ).to_be_visible()
                        location = table.get_by_role("row").filter(
                            has_text="West loading bay"
                        )
                        expect(
                            location.get_by_text("Observed", exact=True)
                        ).to_be_visible()
                        expect(location.get_by_text("14 Alder Lane")).to_be_visible()
                    link.focus()
                    expect(link).to_be_focused()
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"evidence-table-{width}x{height}")
                    link.press("Enter")
                    expect(page).to_have_url(detail_url)
                    expect(page.get_by_role("heading", level=1)).to_have_text(
                        reader_label
                    )
                    if width == 1440:
                        expect(link).to_have_attribute("aria-current", "true")
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(
                        page, engine, f"evidence-table-reader-{width}x{height}"
                    )
                page.goto(list_url)
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "evidence-table-large-text")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "evidence-table-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "evidence-table-forced-colors")
                time_cell = page.get_by_role("cell").filter(has_text=message_time)
                box = time_cell.bounding_box()
                page.mouse.click(
                    box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                )
                expect(page).to_have_url(detail_url)

    def test_communication_evidence_and_retained_attachments(self):
        sender = Person.objects.create(case=self.case, first_name="Alex Sender")
        recipient = Person.objects.create(case=self.case, first_name="Jordan Recipient")
        viewer = self.make_user("communications-viewer")
        audio_filename = "synthetic-" + "recording" * 16 + ".wav"
        CaseMembership.objects.create(case=self.case, user=viewer)
        for engine in self.engines:
            for kind in ("text-message", "phone-call", "facetime"):
                with (
                    self.subTest(engine=engine, kind=kind),
                    self.browser_page(engine, java_script_enabled=False) as (_, page),
                ):
                    self.sign_in(page)
                    page.goto(
                        self.url("core:evidence:create", case_id=self.case.pk)
                        + f"?kind={kind}"
                    )
                    title = f"Synthetic {kind} {engine}"
                    page.get_by_label("Title", exact=True).fill(title)
                    page.get_by_role("button", name=re.compile(r"^Save ")).click()
                    expect(page.get_by_label("Sender", exact=True)).to_be_focused()
                    expect(page.get_by_label("Title", exact=True)).to_have_value(title)
                    page.get_by_label("Sender", exact=True).select_option(
                        str(sender.pk)
                    )
                    page.get_by_label("Recipient", exact=True).select_option(
                        str(recipient.pk)
                    )
                    page.get_by_label("Sender", exact=True).focus()
                    page.get_by_label("Sender", exact=True).press(
                        "Alt+Tab"
                        if engine == "webkit" and sys.platform == "darwin"
                        else "Tab"
                    )
                    expect(page.get_by_label("Recipient", exact=True)).to_be_focused()
                    self.assertNotEqual(
                        page.get_by_label("Recipient", exact=True).evaluate(
                            "node => getComputedStyle(node).outlineStyle"
                        ),
                        "none",
                    )
                    for name in ("Sender", "Recipient"):
                        self.assertGreaterEqual(
                            page.get_by_label(name, exact=True).bounding_box()[
                                "height"
                            ],
                            44,
                        )
                    if kind == "text-message":
                        page.get_by_label("Original message", exact=True).fill(
                            "  Synthetic message <source>\n  "
                        )
                        page.get_by_label("Sent at (UTC)", exact=True).fill(
                            "2026-10-26T12:30:15"
                        )
                    else:
                        page.get_by_label("Call started at (UTC)", exact=True).fill(
                            "2026-10-26T12:30:15"
                        )
                        page.get_by_label("Duration", exact=True).fill("00:00:00")
                        for label, limit in (
                            ("Transcript", settings.PANDECT_MAX_TEXT_BYTES),
                            ("Audio file", settings.PANDECT_MAX_FILE_BYTES),
                        ):
                            expect(
                                page.get_by_label(label)
                            ).to_have_accessible_description(
                                re.compile(re.escape(f"Up to {filesizeformat(limit)}."))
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
                        if kind != "facetime":
                            capture_png(
                                page,
                                path=str(
                                    self.artifacts / f"{engine}-{kind}-form-{width}.png"
                                ),
                                full_page=True,
                            )
                    page.get_by_role("button", name=re.compile(r"^Save ")).click()
                    reader_title = (
                        "Synthetic message <source> · Alex Sender · "
                        "26 Oct 2026, 12:30:15 UTC"
                        if kind == "text-message"
                        else title
                    )
                    expect(
                        page.get_by_role("heading", name=reader_title, exact=True)
                    ).to_be_visible()
                    detail_url = page.url
                    if kind != "text-message":
                        filters = f"?q={engine}&type={kind}&state=all&page=1"
                        filtered_reader = detail_url + filters
                        page.goto(filtered_reader)
                        expect(
                            page.get_by_text(
                                "No transcript or audio.",
                                exact=False,
                            )
                        ).to_be_visible()
                        add_content = page.get_by_role(
                            "link", name="Add transcript or audio", exact=True
                        )
                        add_content.click()
                        page.get_by_role(
                            "link", name="Back to call evidence", exact=True
                        ).click()
                        expect(page).to_have_url(filtered_reader)
                        add_content.click()
                        page.get_by_role("link", name="Cancel", exact=True).click()
                        expect(page).to_have_url(filtered_reader)
                        add_content.click()
                        page.get_by_role(
                            "button", name="Add transcript or audio", exact=True
                        ).click()
                        expect(page.locator(".error-summary")).to_be_visible()
                        page.get_by_label("Transcript", exact=True).fill(
                            "  Supplied synthetic transcript <source>\n  "
                        )
                        page.get_by_label("Audio file", exact=True).set_input_files(
                            {
                                "name": audio_filename,
                                "mimeType": "audio/wav",
                                "buffer": b"Synthetic audio\x00\r\n",
                            }
                        )
                        self.capture(page, engine, f"{kind}-attachment-mobile")
                        page.get_by_role(
                            "button", name="Add transcript or audio", exact=True
                        ).click()
                        filename_heading = page.get_by_role(
                            "heading", name=audio_filename, exact=True
                        )
                        expect(filename_heading).to_be_visible()
                        anchor = filename_heading.locator("..").get_attribute("id")
                        self.assertTrue(anchor.startswith("attachment-"))
                        attachment_id = anchor.removeprefix("attachment-")
                        expect(page).to_have_url(
                            f"{filtered_reader}&audio_attachment={attachment_id}#{anchor}"
                        )
                        page.set_viewport_size({"width": 320, "height": 844})
                        filename_heading.scroll_into_view_if_needed()
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"), 321
                        )
                        self.capture(page, engine, f"{kind}-long-filename-320")
                        self.assertLess(
                            page.get_by_role(
                                "link", name="Download audio"
                            ).bounding_box()["y"],
                            page.get_by_role(
                                "heading", name="Supplied transcript"
                            ).bounding_box()["y"],
                        )
                        with page.expect_download() as event:
                            page.get_by_role(
                                "link", name="Download audio", exact=True
                            ).click()
                        self.assertEqual(
                            Path(event.value.path()).read_bytes(),
                            b"Synthetic audio\x00\r\n",
                        )
                        self.assertEqual(event.value.suggested_filename, audio_filename)
                        with page.expect_download() as transcript:
                            page.get_by_role(
                                "link", name="Download transcript", exact=True
                            ).click()
                        self.assertEqual(
                            Path(transcript.value.path()).read_bytes(),
                            # Native forms submit textarea line endings as CRLF.
                            b"  Supplied synthetic transcript <source>\r\n  ",
                        )
                        self.open_evidence_panel(page, "info")
                        with page.expect_download() as manifest:
                            page.get_by_role(
                                "link", name="Download attachment record", exact=True
                            ).click()
                        self.assertEqual(
                            json.loads(Path(manifest.value.path()).read_bytes())[
                                "schema"
                            ],
                            "pandect.call-attachment.v1",
                        )
                        page.locator(".evidence-info > summary").press("Enter")
                        page.get_by_role(
                            "link", name="Add transcript or audio", exact=True
                        ).click()
                        page.get_by_label("Transcript", exact=True).fill(
                            "Later retained correction"
                        )
                        page.get_by_role(
                            "button", name="Add transcript or audio", exact=True
                        ).click()
                        expect(
                            page.get_by_text("Later retained correction", exact=True)
                        ).to_be_visible()
                        page.get_by_role(
                            "link", name="Browse all recordings and transcripts"
                        ).click()
                        expect(
                            page.get_by_role("heading", name=audio_filename, exact=True)
                        ).to_be_visible()
                    # Capture before attachment navigation, which can leave Linux
                    # WebKit waiting for font readiness after a download.
                    for width, height in ((1440, 900), (390, 844), (320, 844)):
                        page.set_viewport_size({"width": width, "height": height})
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            width + 1,
                        )
                        capture_png(
                            page,
                            path=str(
                                self.artifacts / f"{engine}-{kind}-original-{width}.png"
                            ),
                            full_page=True,
                        )
                    page.emulate_media(
                        color_scheme="dark",
                        forced_colors="active",
                        reduced_motion="reduce",
                    )
                    self.capture(page, engine, f"{kind}-forced-colors")
                    with page.expect_download() as event:
                        page.get_by_role(
                            "link", name="Download original", exact=True
                        ).click()
                    data = json.loads(Path(event.value.path()).read_bytes())
                    self.assertEqual(data["sender_id"], str(sender.pk))
                    self.assertEqual(data["recipient_id"], str(recipient.pk))
                    with self.browser_page(engine, java_script_enabled=False) as (
                        _,
                        page,
                    ):
                        self.sign_in(page, viewer)
                        page.goto(detail_url)
                        expect(
                            page.get_by_role("heading", name=reader_title, exact=True)
                        ).to_be_visible()
                        expect(
                            page.get_by_role(
                                "link", name="Add transcript or audio", exact=True
                            )
                        ).to_have_count(0)
                        expect(
                            page.get_by_role("link", name="Edit details", exact=True)
                        ).to_have_count(0)

    def test_call_attachment_paging_keeps_info_with_the_visible_recordings(self):
        for index in range(20):
            self.make_text_record(f"Synthetic evidence {index}")
        person = Person.objects.create(case=self.case, first_name="Casey")
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic call",
            sender=person,
            recipient=person,
        )
        attachments = [
            CallEvidenceAttachment.objects.create(
                case=self.case,
                phone_call=call,
                uploaded_by=self.owner,
                transcript=f"Supplied synthetic transcript {index}.",
                file=SimpleUploadedFile(
                    f"recording-{index}.wav", wav_bytes(value=index), "audio/wav"
                ),
            )
            for index in range(11)
        ]
        last = attachments[-1]
        first_url = (
            self.url(
                "core:evidence:detail",
                case_id=self.case.pk,
                kind="phone-call",
                evidence_id=call.pk,
            )
            + "?state=all&page=1"
        )
        second_url = first_url + "&attachment_page=2#call-content-heading"
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(first_url)
                recordings = page.get_by_role(
                    "region", name="Recordings and transcripts"
                )
                heading = recordings.get_by_role(
                    "heading", name="Recordings and transcripts", exact=True
                )
                pager = recordings.get_by_role(
                    "navigation", name="Recordings and transcripts pages"
                )
                collection = page.get_by_role("region", name="Evidence records")
                collection.evaluate("list => list.scrollTop = 80")
                expect(collection).to_have_js_property("scrollTop", 80)
                expect(pager).to_contain_text("Page 1 of 2")
                next_page = pager.get_by_role("link", name="Next", exact=True)
                expect(next_page).to_have_js_property("href", second_url)
                next_page.press("Enter")
                expect(page).to_have_url(second_url)
                expect(heading).to_be_focused()
                expect(pager).to_contain_text("Page 2 of 2")
                expect(page.locator("[data-workspace-status]")).to_have_text(
                    "Page 2 of 2"
                )
                expect(collection).to_have_js_property("scrollTop", 80)
                expect(recordings.get_by_role("heading", level=4)).to_have_text(
                    [last.original_filename]
                )

                info = self.open_evidence_panel(page, "info")
                manifests = info.get_by_role("link", name="Download attachment record")
                expect(manifests).to_have_count(1)
                expect(info.get_by_text(last.sha256, exact=True)).to_be_visible()
                expect(info.get_by_text(last.audio_sha256, exact=True)).to_be_visible()
                with page.expect_download() as manifest:
                    manifests.click()
                manifest_bytes = Path(manifest.value.path()).read_bytes()
                self.assertEqual(sha256(manifest_bytes).hexdigest(), last.sha256)
                self.assertEqual(
                    json.loads(manifest_bytes)["transcript"], last.transcript
                )
                info.locator(":scope > summary").press("Enter")

                page.go_back()
                expect(page).to_have_url(first_url)
                expect(pager).to_contain_text("Page 1 of 2")
                expect(recordings.get_by_role("heading", level=4)).to_have_count(10)
                expect(collection).to_have_js_property("scrollTop", 80)
                self.open_evidence_panel(page, "info")
                expect(manifests).to_have_count(10)
                expect(
                    info.get_by_text(attachments[0].sha256, exact=True)
                ).to_be_visible()
                expect(info.get_by_text(last.sha256, exact=True)).to_have_count(0)
                info.locator(":scope > summary").press("Enter")

                page.go_forward()
                expect(page).to_have_url(second_url)
                expect(pager).to_contain_text("Page 2 of 2")
                expect(collection).to_have_js_property("scrollTop", 80)
                self.open_evidence_panel(page, "info")
                expect(manifests).to_have_count(1)
                expect(info.get_by_text(last.sha256, exact=True)).to_be_visible()
                info.locator(":scope > summary").press("Enter")
                previous = pager.get_by_role("link", name="Previous", exact=True)
                expect(previous).to_have_js_property(
                    "href", first_url + "&attachment_page=1#call-content-heading"
                )
                previous.press("Enter")
                expect(pager).to_contain_text("Page 1 of 2")
                expect(heading).to_be_focused()

    def test_evidence_admin_journey(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        self.owner.user_permissions.set(
            Permission.objects.filter(content_type__app_label__in=("text", "document"))
        )
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic document",
            file=SimpleUploadedFile("source.txt", b"Synthetic source bytes."),
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.url("admin:text_textevidence_add"))
                page.get_by_label("Case:", exact=True).select_option(str(self.case.pk))
                page.get_by_label("Title:", exact=True).fill(f"Admin source {engine}")
                page.get_by_label("Body:", exact=True).fill("  Synthetic original.\n ")
                page.locator('input[name="_save"]').click()
                source = page.locator("#result_list").get_by_role(
                    "link", name=f"Admin source {engine}", exact=True
                )
                expect(source).to_be_visible()
                source.click()
                expect(page.locator('textarea[name="body"]')).to_have_count(0)
                expect(page.locator('select[name="case"]')).to_have_count(0)
                expect(
                    page.get_by_role("link", name="Delete", exact=True)
                ).to_have_count(0)
                page.get_by_label("Title:", exact=True).focus()
                page.get_by_label("Title:", exact=True).press("Tab")
                expect(page.get_by_label("Source:", exact=True)).to_be_focused()
                source_details = page.locator("summary").filter(
                    has_text="Additional source details"
                )
                expect(page.get_by_label("Source url:", exact=True)).to_be_hidden()
                source_details.focus()
                source_details.press("Enter")
                expect(page.get_by_label("Source url:", exact=True)).to_be_visible()
                source_details.press("Enter")
                page.get_by_label("Is archived", exact=True).check()
                page.locator('input[name="_continue"]').click()
                expect(page.get_by_label("Is archived", exact=True)).to_be_checked()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    expect(page.get_by_label("Title:", exact=True)).to_be_visible()
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"evidence-admin-{width}-{height}")
                page.goto(
                    self.live_server_url
                    + reverse(
                        "admin:document_documentevidence_change", args=[document.pk]
                    )
                )
                expect(page.get_by_text("source.txt", exact=True)).to_be_visible()
                expect(page.locator('input[type="file"]')).to_have_count(0)
                self.assertNotIn(document.file.name, page.content())
                page.get_by_role("link", name="View on site", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Synthetic document", exact=True)
                ).to_be_visible()
                with page.expect_download() as original:
                    page.locator("header").get_by_role(
                        "link", name="Download original", exact=True
                    ).click()
                self.assertEqual(
                    Path(original.value.path()).read_bytes(), b"Synthetic source bytes."
                )

    def test_long_original_keeps_findings_and_info_reachable(self):
        original = "\n\n".join(
            f"Synthetic source paragraph {number}. "
            "Retain the complete original while keeping the findings and "
            "source details reachable with a keyboard."
            for number in range(1, 81)
        )
        record = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Long synthetic retained source",
            body=original,
            source="Synthetic long-source fixture",
            source_description="\n".join(
                f"Retained attribution line {number}" for number in range(60)
            ),
        )
        url = self.url(
            "core:evidence:detail",
            case_id=self.case.pk,
            kind="text",
            evidence_id=record.pk,
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(url)
                expect(page.locator(".original-text")).to_have_text(original)
                expect(page.locator("h1")).to_have_count(1)
                expect(page.get_by_role("link", name="Jump to findings")).to_have_count(
                    0
                )
                expect(page.locator(".evidence-info-panel")).to_be_hidden()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    page.goto(url)
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"quiet-long-original-{width}x{height}")
                    page.locator(
                        "#evidence-findings-heading"
                    ).scroll_into_view_if_needed()
                    self.capture(page, engine, f"quiet-long-findings-{width}x{height}")
                    self.open_evidence_panel(page, "info")
                    panel = page.locator(".evidence-info-panel")
                    self.assertGreater(
                        panel.evaluate("node => node.scrollHeight"),
                        panel.evaluate("node => node.clientHeight"),
                    )
                    panel.focus()
                    panel.press("PageDown")
                    expect(panel).not_to_have_js_property("scrollTop", 0)
                    expect(page.get_by_text("Added by", exact=True)).to_be_visible()
                    expect(
                        page.get_by_text("Record history", exact=True)
                    ).to_be_visible()
                    expect(page.locator(".original-text")).to_have_text(original)
                    self.capture(page, engine, f"quiet-long-info-{width}x{height}")
                    page.locator(".evidence-info > summary").press("Enter")
                page.locator('input[name="submission_id"]').evaluate(
                    "input => { input.value = 'invalid'; }"
                )
                page.get_by_role("button", name="Run checks", exact=True).press("Enter")
                error = page.locator("#evidence-analysis-error")
                expect(error).to_contain_text("Checks could not start")
                expect(error).to_be_in_viewport()
                expect(error).to_be_focused()
                expect(page.locator(".original-text")).to_have_text(original)
                expect(page.locator(".evidence-info-panel")).to_be_hidden()
                self.capture(page, engine, "quiet-long-original-check-error")

    def test_quiet_evidence_workspace_panels_and_visual_target(self):
        from datetime import UTC, datetime

        from core.analysis.services import start_run
        from core.analysis.tests.testing import image_bytes
        from core.analysis.worker import process_run
        from phone.models import PhoneCallEvidence

        case = Case.objects.create(owner=self.owner, name="Harbour records")
        caller = Person.objects.create(case=case, first_name="Synthetic witness")
        recipient = Person.objects.create(
            case=case, first_name="Synthetic receptionist"
        )
        title = "Interview — Harbour office"
        original = (
            "The harbour office was closed when I arrived at 16:30 on 12 November. "
            "A blue van was parked by the east gate. I called the number on the door, "
            "416-555-0142, but no one answered. I returned the following morning "
            "and spoke with the receptionist."
        )
        titles = (
            "East gate photograph",
            "Vehicle locations.csv",
            "Gatehouse call",
            title,
            "Reception follow-up",
            "Harbour address",
            "Office exterior",
            "Call transcript",
            "Site notes",
            "Delivery receipt",
            "West entrance",
            "Morning observations",
            "North gate notes",
            "Loading bay observations",
        )
        for source_title in reversed(titles):
            values = {
                "case": case,
                "uploaded_by": self.owner,
                "title": source_title,
                "collected_at": datetime(2026, 11, 12, 16, 30, tzinfo=UTC),
            }
            if source_title in {
                "East gate photograph",
                "Office exterior",
                "West entrance",
            }:
                ImageEvidence.objects.create(
                    **values,
                    file=SimpleUploadedFile("gate.png", image_bytes(), "image/png"),
                )
            elif source_title == "Vehicle locations.csv":
                DocumentEvidence.objects.create(
                    **values,
                    file=SimpleUploadedFile(
                        "locations.csv", b"address,time\nHarbour,16:30\n", "text/csv"
                    ),
                )
            elif source_title == "Gatehouse call":
                PhoneCallEvidence.objects.create(
                    **values, sender=caller, recipient=recipient
                )
            elif source_title == "Harbour address":
                LocationEvidence.objects.create(**values, address="Harbour office")
            else:
                record = TextEvidence.objects.create(
                    **values,
                    body=original
                    if source_title == title
                    else "Synthetic retained source.",
                    source="Witness interview" if source_title == title else "",
                )
                if source_title == title:
                    selected = record
        run, _ = start_run(
            self.owner, case.pk, "entities", [{"kind": "text", "id": str(selected.pk)}]
        )
        process_run(run.pk)
        url = self.url(
            "core:evidence:detail",
            case_id=case.pk,
            kind="text",
            evidence_id=selected.pk,
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(url)
                expect(page.locator(".original-text")).to_have_text(original)
                expect(
                    page.locator(".analysis-finding-rows > li").first
                ).to_be_visible()
                expect(page.locator(".evidence-info-panel")).to_be_hidden()
                expect(
                    page.locator(".evidence-more > .evidence-more-panel")
                ).to_be_hidden()
                expect(
                    page.get_by_role("link", name="Edit details", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Save to selection", exact=True)
                ).to_have_count(0)
                analysis = page.locator(".evidence-analyze")
                analysis.locator("summary").press("Enter")
                expect(
                    analysis.get_by_role("link", name="All analysis methods")
                ).to_be_visible()
                expect(
                    analysis.get_by_role("link", name="Extract identifiers and dates")
                ).to_be_visible()
                page.keyboard.press("Escape")
                expect(analysis).not_to_have_attribute("open", "")
                expect(analysis.locator("summary")).to_be_focused()
                expect(page.get_by_role("link", name="Jump to findings")).to_have_count(
                    0
                )
                for width, height in (
                    (1440, 1024),
                    (1440, 900),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    page.locator("h1").scroll_into_view_if_needed()
                    self.capture(page, engine, f"quiet-evidence-{width}x{height}")
                    info = self.open_evidence_panel(page, "info")
                    expect(info.locator(".evidence-info-panel")).to_be_visible()
                    expect(
                        info.get_by_role("link", name="Analysis history", exact=True)
                    ).to_be_visible()
                    expect(info.get_by_text("Added by", exact=True)).to_be_visible()
                    self.capture(page, engine, f"quiet-evidence-info-{width}x{height}")
                    page.keyboard.press("Escape")
                    expect(info).not_to_have_attribute("open", "")
                    expect(info.locator(":scope > summary")).to_be_focused()
                    more = self.open_evidence_panel(page, "more")
                    expect(
                        page.get_by_role("link", name="Edit details")
                    ).to_be_visible()
                    expect(
                        more.get_by_role("button", name="Archive", exact=True)
                    ).to_be_visible()
                    self.capture(page, engine, f"quiet-evidence-more-{width}x{height}")
                    page.keyboard.press("Escape")
                    expect(more).not_to_have_attribute("open", "")
                    expect(more.locator(":scope > summary")).to_be_focused()
                    for summary in (
                        info.locator(":scope > summary"),
                        more.locator(":scope > summary"),
                    ):
                        self.assertGreaterEqual(summary.bounding_box()["height"], 44)
                page.set_viewport_size({"width": 1440, "height": 1024})
                info = self.open_evidence_panel(page, "info")
                page.locator("h1").click()
                expect(info).not_to_have_attribute("open", "")
                more = self.open_evidence_panel(page, "more")
                page.locator("h1").click()
                expect(more).not_to_have_attribute("open", "")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "quiet-evidence-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "quiet-evidence-forced-colors")
                page.emulate_media(color_scheme="light", forced_colors="none")
                page.locator(".analysis-finding-link").first.press("Enter")
                expect(page).not_to_have_url(url)
                expect(page.locator(".analysis-finding").first).to_be_visible()
