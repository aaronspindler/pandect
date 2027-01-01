"""Synthetic complete-findings and supporting-case-tool browser journeys."""

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect

from cases.models import Case, CaseMembership
from config.tests.browser_base import BrowserTestCase
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.catalogue import project_result
from core.analysis.operations import OPERATIONS
from core.analysis.services import start_run
from core.analysis.source_selection import snapshot_sources
from core.analysis.sources import source_id
from core.analysis.tests.test_gateway import CONFIG
from core.analysis.tests.test_graph_leads import relationship
from core.analysis.tests.testing import external_grant_kwargs, graph_photo
from core.analysis.worker import process_run
from core.case_search.tests.fixtures import indexed
from core.models import AnalysisResult, AnalysisRun, CaseAnalysisBatch
from document.models import DocumentEvidence
from geo.models import (
    PersonLocationEvidence,
    VehicleLocationEvidence,
    VehicleLocationImport,
)
from geo.trip_jobs import process_trips
from geo.trip_processing import prepare_case_trips
from people.models import Person
from phone.models import CommunicationContext, PhoneCallEvidence, TextMessageEvidence
from text.models import TextEvidence
from vehicle.models import Vehicle


class InvestigationWorkflowBrowserTests(BrowserTestCase):
    artifact_subdirectory = "investigation-workflows"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("workflow-owner")
        self.viewer = self.make_user("workflow-viewer")
        self.viewer.timezone = "America/Toronto"
        self.viewer.save(update_fields=["timezone"])
        self.case = Case.objects.create(
            owner=self.owner, name="Synthetic workflow case"
        )
        CaseMembership.objects.create(case=self.case, user=self.viewer, role="viewer")
        self.person = Person.objects.create(
            case=self.case, first_name="Synthetic participant"
        )
        self.message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Participant correspondence",
            sender=self.person,
            recipient=self.person,
            body="\n".join(f"person-{index:02}@example.test" for index in range(27))
            + "\n2026-11-15",
            occurred_at=datetime(2026, 11, 15, 12, tzinfo=UTC),
            collected_at=datetime(2026, 11, 16, 12, tzinfo=UTC),
        )
        self.note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Separate retained text",
            body="Another source mentions person-00@example.test.",
        )
        self.batch = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=self.owner,
            status="complete",
            processed_sources=2,
            queued_runs=3,
        )
        for kind, source in (("text-message", self.message), ("text", self.note)):
            run, _ = start_run(
                self.owner,
                self.case.pk,
                "entities",
                [{"kind": kind, "id": str(source.pk)}],
                batch=self.batch,
            )
            process_run(run.pk)
            run.refresh_from_db()
            self.assertEqual(run.status, "complete", run.error_code)
        start_run(
            self.owner,
            self.case.pk,
            "entities",
            [{"kind": "text", "id": str(self.note.pk)}],
            batch=self.batch,
        )

    def capture_layouts(self, page, engine, name, *, section=None):
        for width, height, suffix in (
            (1440, 900, "desktop"),
            (1440, 1024, "desktop-tall"),
            (768, 1024, "tablet"),
            (390, 844, "mobile"),
            (320, 844, "reflow"),
        ):
            page.set_viewport_size({"width": width, "height": height})
            self.assertLessEqual(
                page.evaluate("document.documentElement.scrollWidth"), width + 1
            )
            if section is not None:
                section.evaluate("element => element.scrollIntoView()")
            self.capture(page, engine, f"{name}-{suffix}")
        page.evaluate("document.documentElement.style.fontSize = '200%'")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 321)
        if section is not None:
            section.evaluate("element => element.scrollIntoView()")
        self.capture(page, engine, f"{name}-large-text")
        page.evaluate("document.documentElement.style.fontSize = ''")
        page.set_viewport_size({"width": 1440, "height": 900})

    def test_group_limits_leave_finding_citations_reachable(self):
        url = self.url("core:analysis:graph", case_id=self.case.pk)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
                patch("core.analysis.graph.MAX_GRAPH_ITEMS", 1),
            ):
                # An exhausted query pauses that account's group requests for a minute.
                self.authenticate(
                    page, self.viewer if engine == "chromium" else self.owner
                )
                page.set_viewport_size({"width": 320, "height": 844})
                for view, status, title in (
                    ("groups", 503, "Case totals unavailable"),
                    ("list", 429, "Case groups are busy"),
                ):
                    self.assertEqual(page.goto(f"{url}?view={view}").status, status)
                    expect(page.get_by_role("heading", name=title)).to_be_visible()
                    expect(page.get_by_text("active original")).to_have_count(0)
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 321
                    )
                    self.capture(page, engine, f"graph-limit-{status}")
                page.get_by_role("link", name="Finding citations", exact=True).press(
                    "Enter"
                )
                expect(page.locator(".graph-groups")).to_be_visible()

    @override_settings(PANDECT_AIRGAP=True)
    def test_activity_calendar_week_sources_and_keyboard_return(self):
        vehicle = Vehicle.objects.create(case=self.case, model="Station van")
        for hour in (5, 6):
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Station entrance",
                vehicle=vehicle,
                address="Synthetic station",
                observed_at=datetime(2026, 11, 1, hour, 30, tzinfo=UTC),
            )
        url = self.url("core:evidence:chronology", case_id=self.case.pk)
        for engine in self.engines:
            for scripts in (True, False):
                with (
                    self.subTest(engine=engine, scripts=scripts),
                    self.browser_page(
                        engine, java_script_enabled=scripts, timezone_id="Asia/Tokyo"
                    ) as (_, page),
                ):
                    self.authenticate(page, self.viewer)
                    if not scripts:
                        page.set_viewport_size({"width": 390, "height": 844})
                    page.goto(url + "?view=day&day=2026-11-01")
                    page.get_by_role("link", name="Activity calendar").press("Enter")
                    picker = page.get_by_role("form", name="Choose activity sources")
                    expect(picker.get_by_label("Date", exact=True)).to_have_value(
                        "2026-11-01"
                    )
                    picker.get_by_label("Conversation").select_option(index=1)
                    picker.get_by_label("Vehicle").select_option(str(vehicle.pk))
                    picker.get_by_role("button", name="Show week").press("Enter")
                    week = page.locator("#activity-week")
                    expect(week).to_contain_text("America/Toronto")
                    expect(page.locator(".activity-matrix").last).to_contain_text(
                        "UTC−04:00"
                    )
                    expect(page.locator(".activity-matrix").last).to_contain_text(
                        "UTC−05:00"
                    )
                    if scripts:
                        self.capture_layouts(page, engine, "calendar")
                        page.locator(".activity-matrix").first.focus()
                        self.capture(page, engine, "calendar-hours")
                        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                        self.capture_layouts(
                            page, engine, "calendar-dark", section=week
                        )
                        if engine == "chromium":
                            page.emulate_media(forced_colors="active")
                            self.capture(page, engine, "calendar-forced")
                            page.emulate_media(forced_colors="none")
                            page.evaluate("document.documentElement.style.zoom='4'")
                            self.assertLessEqual(
                                page.evaluate("document.documentElement.scrollWidth"),
                                1441,
                            )
                            page.evaluate("document.documentElement.style.zoom=''")
                    week.get_by_role("link", name="Show UTC times").press("Enter")
                    expect(page.locator(".activity-matrix").last).to_contain_text(
                        "1 Nov 06:00 UTC"
                    )
                    week.get_by_role("link", name="Next week").press("Enter")
                    expect(page.locator("[aria-current=date]")).to_contain_text("8 Nov")
                    expect(picker.get_by_label("Vehicle")).to_have_value(
                        str(vehicle.pk)
                    )
                    week.get_by_role("link", name="Previous week").press("Enter")
                    week.get_by_role("link", name=re.compile("2 observations")).press(
                        "Enter"
                    )
                    expect(
                        page.get_by_role("link", name="Station entrance")
                    ).to_have_count(2)
                    page.get_by_role("link", name="Station entrance").first.press(
                        "Enter"
                    )
                    page.get_by_role("link", name="Back to graph", exact=True).press(
                        "Enter"
                    )
                    page.get_by_role("link", name="Back to activity calendar").press(
                        "Enter"
                    )
                    expect(page.locator("[aria-current=date]")).to_contain_text("1 Nov")
                    expect(picker.get_by_label("Vehicle")).to_have_value(
                        str(vehicle.pk)
                    )
                    expect(picker.get_by_label("Conversation")).not_to_have_value("")

    def test_grouped_graph_keyboard_opens_exact_cited_message_and_returns(self):
        for engine in self.engines:
            for scripts in (True, False):
                with (
                    self.subTest(engine=engine, scripts=scripts),
                    self.browser_page(engine, java_script_enabled=scripts) as (_, page),
                ):
                    self.authenticate(page, self.viewer)
                    if not scripts:
                        page.set_viewport_size({"width": 390, "height": 844})
                    page.goto(self.url("core:analysis:graph", case_id=self.case.pk))
                    page.get_by_role("link", name="Case groups", exact=True).press(
                        "Enter"
                    )
                    pair = page.get_by_role("link", name=re.compile("Person pair"))
                    expect(pair).to_contain_text("1 original · 1 cited")
                    if scripts:
                        self.capture_layouts(page, engine, "graph-groups")
                    pair.press("Enter")
                    day = page.get_by_role("link", name=re.compile("15 Nov 2026"))
                    expect(day).to_contain_text("1 grouped message")
                    day.press("Enter")
                    record = page.get_by_role(
                        "link", name=self.message.title, exact=True
                    )
                    expect(record).to_be_visible()
                    if scripts:
                        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                        self.capture_layouts(page, engine, "graph-day-dark")
                        if engine == "chromium":
                            page.emulate_media(forced_colors="active")
                            self.capture(page, engine, "graph-day-contrast")
                            page.emulate_media(forced_colors="none")
                    page.get_by_role("link", name="Group list", exact=True).press(
                        "Enter"
                    )
                    expect(page.locator(".graph-as-list")).to_be_visible()
                    record.press("Enter")
                    page.wait_for_url(re.compile(f"/text-message/{self.message.pk}/"))
                    page.get_by_role("link", name="Back to graph").press("Enter")
                    expect(record).to_be_visible()
                    page.get_by_role("link", name="Back to dates").press("Enter")
                    day.press("Enter")
                    page.get_by_role("link", name="Inspect citation").press("Enter")
                    expect(page.locator("#citation")).to_have_text(self.message.title)
                    expect(page.locator("#citation")).to_be_focused()
                    back = page.get_by_role("link", name="Back to group", exact=True)
                    target = back.get_attribute("href")
                    self.assertTrue(target.endswith(f"#record-{self.message.pk}"))
                    edge = page.locator('#graph a[aria-current="true"]').get_attribute(
                        "id"
                    )
                    page.get_by_role("link", name="Open original", exact=True).press(
                        "Enter"
                    )
                    page.wait_for_url(re.compile(f"/text-message/{self.message.pk}/"))
                    page.get_by_role("link", name="Back to graph").press("Enter")
                    expect(page.locator(f"#{edge}")).to_be_focused()
                    expect(back).to_have_attribute("href", target)
                    page.get_by_role("link", name="Close citation").press("Enter")
                    expect(page.locator("#citation")).to_have_count(0)
                    expect(page.locator(f"#{edge}")).to_be_focused()
                    pager = page.get_by_role("navigation", name="Graph pages")
                    pager.get_by_role("link", name="Next").press("Enter")
                    expect(pager).to_contain_text("Page 2 of")
                    page.reload()
                    expect(back).to_have_attribute("href", target)
                    back.press("Enter")
                    expect(page).to_have_url(self.live_server_url + target)
                    expect(record).to_be_visible()
                    expect(page.locator(".graph-as-list")).to_be_visible()

    def test_shared_originals_keyboard_across_finding_pages(self):
        for engine in self.engines:
            for scripts in (True, False):
                with (
                    self.subTest(engine=engine, scripts=scripts),
                    self.browser_page(engine, java_script_enabled=scripts) as (_, page),
                ):
                    self.authenticate(page, self.viewer)
                    if not scripts:
                        page.set_viewport_size({"width": 390, "height": 844})
                    page.goto(self.url("core:analysis:graph", case_id=self.case.pk))
                    page.get_by_role("link", name="Shared originals", exact=True).press(
                        "Enter"
                    )
                    choices = page.get_by_role(
                        "checkbox", name=re.compile(self.message.title)
                    )
                    expect(choices.first).to_be_visible()
                    choices.first.press("Space")
                    expect(choices.first).to_be_checked()
                    if scripts:
                        self.capture_layouts(page, engine, "shared-choose")
                    page.get_by_role("button", name="Next", exact=True).press("Enter")
                    expect(
                        page.get_by_text("1 selected on other pages", exact=False)
                    ).to_be_visible()
                    choices.first.press("Space")
                    expect(choices.first).to_be_checked()
                    page.get_by_role("button", name="Compare findings").press("Enter")
                    expect(
                        page.get_by_text("1 shared original", exact=True)
                    ).to_be_visible()
                    citations = page.get_by_role(
                        "link", name=re.compile("Inspect citation to")
                    )
                    expect(citations).to_have_count(2)
                    if scripts:
                        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                        self.capture_layouts(page, engine, "shared-results-dark")
                        if engine == "chromium":
                            page.emulate_media(forced_colors="active")
                            self.capture(page, engine, "shared-contrast")
                            page.emulate_media(forced_colors="none")
                    picked = citations.last
                    link_id = picked.get_attribute("id")
                    picked.press("Enter")
                    expect(page.locator("#citation")).to_have_text(self.message.title)
                    expect(page.locator(f"#{link_id}")).to_have_attribute(
                        "aria-current", "true"
                    )
                    page.get_by_role("link", name="Open original", exact=True).press(
                        "Enter"
                    )
                    page.wait_for_url(re.compile(f"/text-message/{self.message.pk}/"))
                    page.get_by_role("link", name="Back to graph", exact=True).press(
                        "Enter"
                    )
                    expect(page.locator("#citation")).to_have_text(self.message.title)
                    page.get_by_role("link", name="Back to shared originals").press(
                        "Enter"
                    )
                    expect(picked).to_be_visible()
                    self.assertEqual(urlsplit(page.url).fragment, link_id)
                    page.get_by_role("link", name="Change findings").press("Enter")
                    expect(choices.first).to_be_checked()

    def test_graph_lead_keyboard_review_and_source_return(self):
        quote = "Morgan denied meeting Robin"
        for engine in self.engines:
            for scripts in (True, False):
                with (
                    self.subTest(engine=engine, scripts=scripts),
                    self.browser_page(engine, java_script_enabled=scripts) as (_, page),
                ):
                    record = self.db(
                        TextEvidence.objects.create,
                        case=self.case,
                        uploaded_by=self.owner,
                        title="Retained account",
                        body=f"Earlier. {quote}. Later.",
                    )
                    self.db(relationship, self.case, record, quote)
                    self.authenticate(page, self.owner)
                    if not scripts:
                        page.set_viewport_size({"width": 390, "height": 844})
                    graph = self.url("core:analysis:graph", case_id=self.case.pk)
                    page.goto(graph)
                    toggle = page.get_by_role("switch", name="Show suggested leads")
                    lead = page.locator(".graph-group a").filter(has_text=quote)
                    expect(toggle).not_to_be_checked()
                    expect(lead).to_have_count(0)
                    toggle.press("Space")
                    expect(toggle).to_be_checked()
                    expect(lead).to_contain_text("Denied · Awaiting review")
                    if scripts:
                        self.capture_layouts(page, engine, "graph-lead")
                    lead.press("Enter")
                    # Native fragment focus can take Enter from the next control.
                    citation = page.locator("#citation")
                    expect(citation).to_be_focused()
                    reader = page.locator(".graph-reader")
                    expect(reader).to_contain_text("Denied · Awaiting review")
                    expect(reader.locator("blockquote")).to_have_text(quote)
                    if scripts:
                        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                        self.capture_layouts(
                            page, engine, "graph-lead-reader", section=reader
                        )
                    reader.get_by_role("link", name="Open original").press("Enter")
                    page.wait_for_url("**#cited-passage")
                    passage = page.locator("mark#cited-passage")
                    expect(passage).to_have_text(quote)
                    expect(passage).to_be_focused()
                    page.get_by_role("link", name="Back to graph").press("Enter")
                    expect(lead).to_be_focused()
                    review = page.get_by_role("link", name="Review relationship")
                    review.press("Enter")
                    review_row = page.locator(".relationship-list > li")
                    expect(review_row).to_be_focused()
                    expect(review_row.locator("blockquote")).to_have_text(quote)
                    page.get_by_role("button", name="Accept lead").press("Enter")
                    expect(review_row).to_contain_text("Denied · Accepted")
                    expect(review_row).to_be_focused()
                    page.get_by_role("link", name="Back to graph").press("Enter")
                    expect(toggle).to_be_checked()
                    toggle.press("Enter")
                    expect(toggle).not_to_be_checked()
                    expect(lead).to_contain_text("Denied · Accepted")
                    lead.press("Enter")
                    expect(citation).to_be_focused()
                    review.press("Enter")
                    expect(review_row).to_be_focused()
                    page.get_by_role("button", name="Reject lead").press("Enter")
                    expect(review_row).to_contain_text("Denied · Rejected")
                    expect(review_row).to_be_focused()
                    page.get_by_role("link", name="Back to graph").press("Enter")
                    expect(toggle).not_to_be_checked()
                    toggle.press("Space")
                    expect(toggle).to_be_checked()
                    expect(lead).to_have_count(0)

    def _graph_photo(self):
        photo, inputs, items = graph_photo(self.case)
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="plate_ocr",
            method_version="1",
            inputs=inputs,
            status="complete",
        )
        project_result(
            AnalysisResult.objects.create(
                case=self.case, run=run, data={"items": items}
            )
        )
        return photo, items

    def test_review_graph_handoff_with_keyboard(self):
        _, items = self._graph_photo()
        editor = self.make_user("handoff-editor")
        CaseMembership.objects.create(case=self.case, user=editor, role="editor")
        for engine in self.engines:
            for scripts in (True, False):
                with (
                    self.subTest(engine=engine, scripts=scripts),
                    self.browser_page(engine, java_script_enabled=scripts) as (_, page),
                ):
                    self.authenticate(page, self.owner if scripts else editor)
                    if not scripts:
                        page.set_viewport_size({"width": 320, "height": 844})
                    page.goto(
                        self.url("core:analysis:graph", case_id=self.case.pk)
                        + "?view=shared"
                    )
                    for item in items:
                        page.get_by_role(
                            "checkbox", name=re.compile(item["text"])
                        ).press("Space")
                    page.get_by_role("button", name="Preview handoff").press("Enter")
                    expect(
                        page.get_by_text("1 shared original", exact=True)
                    ).to_be_visible()
                    page.get_by_text("Preview JSON manifest", exact=True).press("Enter")
                    expect(page.locator(".graph-manifest pre")).to_contain_text(
                        "finding-to-original"
                    )
                    page.get_by_role("button", name="Save version 1").press("Enter")
                    with page.expect_download() as waiting:
                        page.get_by_role("button", name="Download manifest").press(
                            "Enter"
                        )
                    data = json.loads(Path(waiting.value.path()).read_text())
                    self.assertEqual(data["coverage"]["shared"], 1)
                    page.get_by_role(
                        "link", name="Choose findings for a new version"
                    ).press("Enter")
                    choice = page.get_by_role(
                        "checkbox", name=re.compile(items[0]["text"])
                    )
                    expect(choice).to_be_checked()
                    choice.press("Space")
                    page.get_by_role("button", name="Preview handoff").press("Enter")
                    page.get_by_role("button", name="Save version 2").press("Enter")
                    page.get_by_role("button", name="Compare with version 2").press(
                        "Enter"
                    )
                    expect(
                        page.get_by_role("heading", name="Citations", exact=True)
                    ).to_be_visible()
                    expect(page.get_by_text("Removed", exact=True)).to_have_count(2)
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )

    def test_graph_shared_photo_keyboard_and_return(self):
        photo, items = self._graph_photo()
        for engine in self.engines:
            for scripts in (True, False):
                with (
                    self.subTest(engine=engine, scripts=scripts),
                    self.browser_page(engine, java_script_enabled=scripts) as (_, page),
                ):
                    self.authenticate(page, self.viewer)
                    if not scripts:
                        page.set_viewport_size({"width": 390, "height": 844})
                    page.goto(self.url("core:analysis:index", case_id=self.case.pk))
                    if not scripts:
                        page.locator(".rail-menu > summary").press("Enter")
                    page.get_by_role("link", name="Investigation graph").press("Enter")
                    graph = page.get_by_role("region", name="Originals and findings")
                    expect(graph.get_by_text(photo.title, exact=True)).to_have_count(1)
                    expect(
                        graph.get_by_role("link", name=re.compile("Cites Harbour"))
                    ).to_have_count(2)
                    for item in items:
                        link = graph.get_by_role(
                            "link", name=re.compile("^" + item["text"])
                        )
                        link.focus()
                        expect(link).to_be_focused()
                        link.press("Enter")
                        reader = page.get_by_role(
                            "region", name=photo.title, exact=True
                        )
                        expect(
                            reader.get_by_role("heading", name=item["label"])
                        ).to_be_visible()
                        for section in (link, reader):
                            expect(section.get_by_text("Low OCR score")).to_be_visible(
                                visible=item is items[0]
                            )
                        expect(link).to_have_attribute("aria-current", "true")
                        expect(
                            graph.get_by_text("Cited by selected finding")
                        ).to_have_count(1)
                        expect(
                            graph.get_by_text(self.note.title, exact=True)
                        ).to_be_visible()
                        preview = reader.get_by_role(
                            "img", name="Cited region on the original image"
                        )
                        expect(preview).not_to_have_js_property("naturalWidth", 0)
                        if scripts and item is items[0]:
                            self.capture_layouts(page, engine, "graph", section=reader)
                            page.emulate_media(
                                color_scheme="dark", reduced_motion="reduce"
                            )
                            self.capture(page, engine, "graph-dark")
                            if engine == "chromium":
                                page.emulate_media(forced_colors="active")
                                self.capture(page, engine, "graph-forced")
                                page.emulate_media(forced_colors="none")
                        reader.get_by_role("link", name="Open original").press("Enter")
                        page.wait_for_url(re.compile(f"/image/{photo.pk}/"))
                        page.get_by_role("link", name="Back to graph").press("Enter")
                        expect(link).to_be_focused()
                        expect(link).to_have_attribute("aria-current", "true")
                        expect(
                            reader.get_by_role("heading", name=item["label"])
                        ).to_be_visible()

                    reader.get_by_role("link", name="Close citation").press("Enter")
                    expect(reader).to_have_count(0)
                    expect(link).to_be_focused()
                    pager = page.get_by_role("navigation", name="Graph pages")
                    pager.get_by_role("link", name="Next").press("Enter")
                    expect(pager).to_contain_text("Page 2 of")
                    expect(reader).to_have_count(0)
                    expect(graph.get_by_text(photo.title, exact=True)).to_have_count(0)

    @override_settings(PANDECT_AI_GATEWAY=CONFIG)
    def test_compare_claim_with_keyboard_and_no_javascript(self):
        external_grant_kwargs(self.case, "content_events")
        claim_text = "Booking R41 was cancelled."
        claim = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Message about a booking",
            sender=self.person,
            recipient=self.person,
            body=f"Tuesday update: {claim_text}",
        )
        response_quote = "Reservation R41 has been cancelled."
        comparison = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Booking cancellation notice",
            body=f"Automatic confirmation. {response_quote}",
        )
        mock_reply = {
            "items": [
                {
                    "source_id": source_id({"kind": "text", "id": comparison.pk}),
                    "status": "supporting",
                    "quote": response_quote,
                    "reason": "The notice reports cancellation for the same booking.",
                }
            ]
        }
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("core:analysis:create", case_id=self.case.pk))
                page.get_by_role("link", name="Compare a claim", exact=True).press(
                    "Enter"
                )
                for title in (claim.title, comparison.title):
                    control = page.get_by_role("checkbox", name=title)
                    control.focus()
                    expect(control).to_be_focused()
                    control.press("Space")
                    expect(control).to_be_checked()
                page.get_by_role("button", name="Choose claim", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Choose the claim")
                ).to_be_visible()
                page.get_by_label("Claim source", exact=True).select_option(
                    source_id({"kind": "text-message", "id": claim.pk})
                )
                quotation = page.get_by_label("Exact quotation", exact=True)
                quotation.fill(claim_text)
                self.capture_layouts(page, engine, "claim-comparison-choose")
                quotation.focus()
                expect(quotation).to_be_focused()
                page.get_by_role("button", name="Compare claim", exact=True).press(
                    "Enter"
                )
                expect(page.get_by_text("Queued", exact=True).first).to_be_visible()
                run_id = UUID(page.url.rstrip("/").split("/")[-1])
                with patch(
                    "core.analysis.gateway.GatewayClient.infer", return_value=mock_reply
                ):
                    self.db(process_run, run_id)
                page.reload()
                finding = page.get_by_role("article", name="Potentially supporting")
                expect(finding).to_be_visible()
                expect(finding.get_by_text(response_quote, exact=True)).to_be_visible()
                expect(
                    finding.get_by_role("paragraph").filter(has_text="AI suggestion")
                ).to_be_visible()
                passages = page.locator("#claim-passages")
                toggle = passages.get_by_text("Compare passages", exact=False)
                toggle.press("Enter")
                highlight = passages.get_by_text(response_quote, exact=True)
                expect(highlight).to_be_visible()
                expect(
                    passages.locator("blockquote").filter(has_text=response_quote)
                ).to_have_text(comparison.body)
                toggle.press("Enter")
                expect(highlight).to_be_hidden()
                self.capture_layouts(page, engine, "claim-comparison-result")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "claim-comparison-result-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "claim-comparison-result-forced-colors")
                finding.get_by_role("link", name=comparison.title, exact=True).press(
                    "Enter"
                )
                expect(page.get_by_text(comparison.body, exact=True)).to_be_visible()

    def test_value_sort_group_cue_opens_the_original_and_restores_the_list(self):
        export = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Weekend Crew",
            file=SimpleUploadedFile("synthetic.csv", b"Synthetic group export"),
        )
        group = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Message to Weekend Crew",
            body="Please don’t tell Morgan about the pickup.",
            group_source=export,
            sender=self.person,
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=group,
            source_document=export,
            source_sha256=export.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            parser_version="test.v1",
            timezone="UTC",
            raw_sender=str(self.person),
        )
        inputs = snapshot_sources(self.case, [{"kind": "text-message", "id": group.pk}])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="message_leads",
            method_version="test",
            inputs=inputs,
            status="complete",
        )
        source_id = inputs[0]["id"]
        item = {
            "label": "Possible request for secrecy",
            "text": group.body,
            "values": {"category": "secrecy", "status": "AI suggestion"},
            "source_ids": [source_id],
            "anchors": [{"source_id": source_id, "start": 0, "end": len(group.body)}],
        }
        project_result(
            AnalysisResult.objects.create(
                case=self.case, run=run, data={"items": [item]}
            )
        )
        browse = self.url("core:analysis:browse", case_id=self.case.pk)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.goto(browse)
                page.get_by_label("Sort by").select_option("value")
                page.get_by_role("button", name="Apply filters").press("Enter")
                first = page.locator(".analysis-finding-rows > li").first
                expect(first).to_contain_text("Possible request for secrecy")
                self.capture_layouts(page, engine, "highest-value-findings")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "highest-value-findings-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "highest-value-findings-forced-colors")
                page.emulate_media(forced_colors="none")
                first.get_by_role("link", name="View cited evidence").press("Enter")
                expect(page.locator("#finding-evidence-1")).to_be_focused()
                sources = page.get_by_role("region", name="Cited evidence")
                expect(sources).to_contain_text("Group export · Weekend Crew")
                expect(sources.get_by_text(group.body, exact=True)).to_be_visible()
                expect(
                    sources.get_by_role("link", name="View in conversation")
                ).to_have_count(0)
                sources.get_by_role("link", name=re.compile(r"Imported message")).press(
                    "Enter"
                )
                # The reader can expose Back before native fragment focus lands.
                page.wait_for_url(re.compile(rf"/{group.pk}/.*#cited-passage$"))
                expect(page.locator("#cited-passage")).to_be_focused()
                page.get_by_role("link", name="Back to finding", exact=True).press(
                    "Enter"
                )
                expect(page.locator("#finding-1")).to_be_focused()
                page.get_by_role("link", name="Back to findings", exact=True).press(
                    "Enter"
                )
                expect(first).to_be_focused()
                expect(page.get_by_label("Sort by")).to_have_value("value")
                page.set_viewport_size({"width": 390, "height": 844})
                summary = page.locator(".catalogue-menu > summary")
                expect(summary).to_have_text("Filters and sort · Applied")
                expect(page.locator(".catalogue-menu[open]")).to_have_count(0)
                summary.press("Enter")
                filters = page.locator(".catalogue-fields").bounding_box()
                results = page.locator(".catalogue-results").bounding_box()
                self.assertLessEqual(filters["y"] + filters["height"], results["y"])
                page.get_by_role("link", name="Clear filters and sort").press("Enter")
                expect(page).not_to_have_url(re.compile(r"[?&]sort="))
                page.goto(f"{browse}?sort=obsolete")
                page.get_by_role("link", name="Clear filters and sort").press("Enter")
                expect(page).to_have_url(re.compile(rf"^{re.escape(browse)}\??$"))

    def test_open_page_two_passage_locate_source_and_return_to_ranked_row(self):
        directory = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Route directory",
            body="\n\n".join(
                f"Route {n:02} · route{n:02}@example.test" for n in range(1, 28)
            ),
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "entities",
            [{"kind": "text", "id": str(directory.pk)}],
        )
        process_run(run.pk)
        for number in range(26):
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Later note {number}",
                body="Synthetic supporting material.",
            )
        url = self.url("core:analysis:browse", case_id=self.case.pk)
        url += f"?kind=text&evidence={directory.pk}&method=entities&sort=value&page=2"
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, self.viewer)
                page.set_viewport_size({"width": 1212, "height": 799})
                page.goto(url)
                row = page.locator(".analysis-finding-rows > li").filter(
                    has_text="route27@example.test"
                )
                row_id = row.get_attribute("id")
                row.get_by_role(
                    "link", name="Route directory · Open cited passage"
                ).press("Enter")
                expect(page).to_have_url(re.compile(r"#cited-passage$"))
                passage_url = page.url
                mark = page.locator("mark#cited-passage")
                expect(mark).to_have_text("route27@example.test")
                expect(mark).to_be_focused()
                expect(mark).to_be_in_viewport()
                self.assertGreater(mark.bounding_box()["y"], 150)
                self.capture(page, engine, "catalogue-verified-passage")
                page.get_by_role("link", name="Show in list", exact=True).press("Enter")
                expect(page).to_have_url(re.compile(f"#workspace-row-{directory.pk}$"))
                selected = page.locator(".evidence-row.is-selected")
                expect(selected).to_contain_text(directory.title)
                expect(selected).to_be_in_viewport()
                expect(mark).to_have_text("route27@example.test")
                expect(mark).to_be_in_viewport()
                page.get_by_role("link", name="Back to findings", exact=True).press(
                    "Enter"
                )
                expect(page).to_have_url(f"{url}#{row_id}")
                expect(row).to_be_focused()
            with (
                self.subTest(engine=engine, javascript=False),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page, self.viewer)
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(passage_url)
                expect(
                    page.get_by_role("link", name="Back to findings")
                ).to_be_visible()
                locate = page.get_by_role("link", name="Show in list", exact=True)
                expect(locate).to_be_visible()
                locate.press("Enter")
                expect(page).to_have_url(
                    self.url("core:evidence:list", case_id=self.case.pk)
                    + f"?page=2#workspace-row-{directory.pk}"
                )
                target = page.locator(f"#workspace-row-{directory.pk}")
                expect(target).to_be_focused()
                expect(target).to_be_in_viewport()
                self.capture(page, engine, "catalogue-located-mobile")

    def test_findings_reset_links_keep_their_scope_after_live_paging(self):
        from core.models import AnalysisFinding

        findings = AnalysisFinding.objects.filter(
            case=self.case, preview__contains="@example.test"
        )
        self.enterContext(
            indexed(
                self.case,
                [("finding", "", key) for key in findings.values_list("pk", flat=True)],
            )
        )
        filters = {
            "q": "person-",
            "evidence": str(self.message.pk),
            "kind": "text-message",
            "method": "entities",
            "person": str(self.person.pk),
            "history": "all",
            "sort": "value",
            "weak": "1",
        }
        resets = {
            "Clear search": {"q"},
            "Clear filters and sort": {"method", "kind", "person", "history", "sort"},
            "Clear evidence filter": {"evidence", "kind"},
        }
        browse_path = reverse(
            "core:analysis:browse", args=[self.case.pk], query=filters
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, self.viewer)
                page.goto(self.live_server_url + browse_path)
                search = page.get_by_role("searchbox", name="Search findings")
                with page.expect_response(
                    lambda response: (
                        response.headers.get("x-pandect-live") == "collection"
                        and "q=%40example.test" in response.url
                    )
                ):
                    search.fill("@example.test")
                expect(page).to_have_url(re.compile(r"[?&]q=%40example\.test(?:&|$)"))
                pages = page.get_by_role("navigation", name="Finding pages")
                with page.expect_response(
                    lambda response: (
                        response.headers.get("x-pandect-live") == "collection"
                        and "page=2" in response.url
                    )
                ):
                    pages.get_by_role("link", name="Next", exact=True).press("Enter")
                expect(pages).to_contain_text("Page 2 of 2")
                active = filters | {"q": "@example.test"}
                for label, cleared in resets.items():
                    reset = page.get_by_role("link", name=label, exact=True)
                    self.assertEqual(
                        parse_qs(urlsplit(reset.get_attribute("href")).query),
                        {
                            key: [value]
                            for key, value in active.items()
                            if key not in cleared
                        },
                    )

    def test_findings_person_connections_chronology_and_processing_without_javascript(
        self,
    ):
        from core.models import AnalysisFinding

        findings = AnalysisFinding.objects.filter(
            case=self.case, preview__contains="person-00@example.test"
        )
        self.enterContext(
            indexed(
                self.case,
                [("finding", "", key) for key in findings.values_list("pk", flat=True)],
            )
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.goto(self.url("cases:case_detail", case_id=self.case.pk))
                expect(page).to_have_url(
                    self.url("core:analysis:index", case_id=self.case.pk)
                )
                expect(
                    page.get_by_role("heading", name="Case overview", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Selections", exact=True)
                ).to_have_count(0)
                navigation = page.get_by_role("navigation", name="Investigation")
                expect(
                    navigation.get_by_role("link", name="Case overview", exact=True)
                ).to_have_attribute("aria-current", "page")
                expect(
                    page.get_by_role("link", name="Add evidence", exact=True)
                ).to_have_count(0)
                navigation.get_by_role("link", name="Evidence", exact=True).press(
                    "Enter"
                )
                expect(
                    navigation.get_by_role("link", name="Evidence", exact=True)
                ).to_have_attribute("aria-current", "page")
                navigation.get_by_role("link", name="Processing", exact=True).press(
                    "Enter"
                )
                expect(
                    navigation.get_by_role("link", name="Processing", exact=True)
                ).to_have_attribute("aria-current", "page")
                expect(
                    page.get_by_role("button", name="Run local checks", exact=True)
                ).to_have_count(0)
                navigation.get_by_role("link", name="Case overview", exact=True).press(
                    "Enter"
                )
                self.capture_layouts(page, engine, "case-tools")
                browse = page.get_by_role("main").get_by_role(
                    "link", name="Review top findings", exact=True
                )
                browse.focus()
                expect(browse).to_be_focused()
                browse.press("Enter")
                expect(
                    page.get_by_role("heading", name="Findings", exact=True, level=1)
                ).to_be_visible()
                for label in (
                    "Search findings",
                    "Method",
                    "Evidence type",
                    "Person",
                    "Result history",
                    "Sort by",
                ):
                    expect(page.get_by_label(label, exact=True)).to_be_visible()
                toolbar = page.get_by_role("form", name="Filter findings")
                query = toolbar.get_by_label("Search findings", exact=True)
                apply = toolbar.get_by_role("button", name="Apply filters", exact=True)
                query_bounds = query.bounding_box()
                apply_bounds = apply.bounding_box()
                self.assertLess(
                    query_bounds["y"], apply_bounds["y"] + apply_bounds["height"]
                )
                self.assertLess(
                    apply_bounds["y"], query_bounds["y"] + query_bounds["height"]
                )
                toolbar_bounds = toolbar.bounding_box()
                first_row = page.locator(".analysis-finding-rows > li").first
                self.assertLessEqual(
                    toolbar_bounds["y"] + toolbar_bounds["height"],
                    first_row.bounding_box()["y"],
                )
                method = page.get_by_role("combobox", name="Method", exact=True)
                filters = page.locator("form summary").filter(has_text="Filters")
                page.set_viewport_size({"width": 390, "height": 844})
                expect(toolbar.get_by_label("Sort by")).to_have_value("value")
                expect(method).to_be_hidden()
                filters.press("Enter")
                expect(method).to_be_visible()
                filters.press("Enter")
                expect(method).to_be_hidden()
                page.set_viewport_size({"width": 1440, "height": 900})
                next_control = (
                    "Alt+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Tab"
                )
                submit = toolbar.get_by_role("button", name="Submit findings search")
                query.press(next_control)
                expect(submit).to_be_focused()
                submit.press(next_control)
                expect(method).to_be_focused()
                sort = toolbar.get_by_label("Sort by")
                sort.select_option("value")
                apply.press("Enter")
                expect(first_row).to_contain_text("person-00@example.test")
                pages = page.get_by_role("navigation", name="Finding pages")
                pages.get_by_role("link", name="Next").press("Enter")
                expect(pages).to_contain_text("Page 2")
                self.capture_layouts(page, engine, "catalogue-page-two")
                query.fill("person-00@example.test")
                page.get_by_label("Person").select_option(str(self.person.pk))
                apply.press("Enter")
                expect(page.locator(".analysis-finding-rows > li")).to_have_count(1)
                self.capture_layouts(page, engine, "catalogue-filtered")
                finding = page.locator(".analysis-finding-rows > li a").first
                finding.focus()
                finding.press("Enter")
                expect(page.locator("#finding-1")).to_be_visible()
                page.get_by_role("link", name="Back to findings", exact=True).press(
                    "Enter"
                )
                expect(page.get_by_label("Search findings")).to_have_value(
                    "person-00@example.test"
                )
                expect(page.get_by_label("Person")).to_have_value(str(self.person.pk))
                expect(sort).to_have_value("value")
                page.set_viewport_size({"width": 390, "height": 844})
                expect(page.get_by_label("Person")).to_be_visible()
                page.set_viewport_size({"width": 1440, "height": 900})

                page.goto(
                    self.url(
                        "people:detail", case_id=self.case.pk, person_id=self.person.pk
                    )
                )
                expect(
                    page.get_by_role("heading", name="Related evidence", exact=True)
                ).to_be_visible()
                self.capture_layouts(page, engine, "person-related")
                page.get_by_role("link", name=re.compile(r"^Findings · ")).press(
                    "Enter"
                )
                expect(page).to_have_url(re.compile(r"#related-findings$"))
                self.capture(page, engine, "person-related-findings")
                related = page.get_by_role(
                    "link", name="Browse related evidence", exact=True
                )
                related.focus()
                related.press("Enter")
                message_path = reverse(
                    "core:evidence:detail",
                    kwargs={
                        "case_id": self.case.pk,
                        "kind": "text-message",
                        "evidence_id": self.message.pk,
                    },
                )
                message_link = page.locator(
                    f'a.evidence-row[href="{message_path}?person={self.person.pk}"]'
                )
                expect(message_link).to_be_visible()
                self.assertIn(f"person={self.person.pk}", page.url)
                expect(message_link).to_contain_text("person-00@example.test")
                sender = (
                    page.get_by_role("row")
                    .filter(has=message_link)
                    .get_by_role(
                        "cell", name=f"Sender {self.person.first_name}", exact=True
                    )
                )
                expect(sender).to_be_visible()
                message_link.press("Enter")
                page.get_by_role("navigation", name="Evidence actions").get_by_role(
                    "link", name=re.compile(r"^Findings \(\d+\)$")
                ).press("Enter")
                expect(page).to_have_url(re.compile(r"#evidence-findings-heading$"))

                page.goto(self.url("core:analysis:connections", case_id=self.case.pk))
                self.capture_layouts(page, engine, "connections")
                group = (
                    page.locator(".analysis-finding-rows a")
                    .filter(has_text="person-00@example.test")
                    .first
                )
                group.focus()
                group.press("Enter")
                expect(
                    page.get_by_role("heading", name="Email occurrences", exact=True)
                ).to_be_visible()
                expect(page.locator(".analysis-finding-rows > li")).to_have_count(2)
                expect(page.locator("blockquote")).to_have_count(2)
                occurrence = page.locator(".analysis-finding-rows > li").filter(
                    has_text=self.message.title
                )
                expect(occurrence).to_contain_text("Reported sender")
                expect(occurrence).to_contain_text("Message time")
                expect(occurrence).to_contain_text("Collected")
                self.capture_layouts(page, engine, "connection-occurrences")
                for action in (
                    "Open cited passage",
                    "View in conversation",
                    "View cited evidence",
                    "person-00@example.test",
                ):
                    link = occurrence.get_by_role("link", name=action)
                    destination = self.live_server_url + link.get_attribute("href")
                    link.press("Enter")
                    # The Back link can render before native fragment focus lands.
                    page.wait_for_url(destination)
                    expect(page.locator(":target")).to_be_focused()
                    if action == "Open cited passage":
                        expect(page.locator("mark#cited-passage")).to_have_text(
                            "person-00@example.test"
                        )
                    page.get_by_role("link", name="Back to comparison").press("Enter")
                    expect(occurrence).to_be_focused()

                page.goto(self.url("core:evidence:chronology", case_id=self.case.pk))
                expect(
                    page.get_by_text("Times shown in America/Toronto", exact=True)
                ).to_be_visible()
                self.capture_layouts(page, engine, "chronology")
                page.get_by_role("link", name="Show UTC times").press("Enter")
                expect(
                    page.get_by_text("Times shown in UTC", exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="Show local times").press("Enter")
                page.get_by_role(
                    "link", name="Extracted date references", exact=True
                ).press("Enter")
                expect(
                    page.get_by_role(
                        "heading", name="Extracted date references", exact=True
                    )
                ).to_be_visible()
                self.capture_layouts(page, engine, "extracted-date-references")
                page.get_by_role("navigation", name="Chronology views").get_by_role(
                    "link", name="Recorded chronology", exact=True
                ).press("Enter")
                page.locator("details > summary").filter(
                    has_text="Filter chronology"
                ).press("Enter")
                page.locator('select[name="category"]').select_option("acquired")
                page.get_by_role("button", name="Apply filters").press("Enter")
                expect(
                    page.get_by_role("heading", name="Acquisition times", exact=True)
                ).to_be_visible()

                page.goto(
                    self.url("core:analysis:processing", case_id=self.case.pk)
                    + f"?batch={self.batch.pk}"
                )
                expect(page.locator("#in-progress-heading")).to_be_hidden()
                page.get_by_role("navigation", name="Processing overview").get_by_role(
                    "link", name="Processing 0"
                ).click()
                expect(page.locator("#in-progress-heading")).to_be_visible()
                expect(
                    page.locator(
                        "section[aria-labelledby='in-progress-heading'] "
                        ".analysis-history-row"
                    )
                ).to_have_count(0)
                expect(
                    page.locator("#processing-history .analysis-history-row")
                ).to_have_count(3)
                page.get_by_role("link", name="Refresh status").press("Enter")
                self.capture_layouts(page, engine, "processing")
                self.db(
                    CaseMembership.objects.filter(
                        case=self.case, user=self.viewer
                    ).delete
                )
                denied = page.goto(
                    self.url("core:analysis:browse", case_id=self.case.pk)
                )
                self.assertEqual(denied.status, 404)
                self.db(
                    CaseMembership.objects.create,
                    case=self.case,
                    user=self.viewer,
                    role="viewer",
                )
            with self.browser_page(engine, java_script_enabled=False) as (_, page):
                self.sign_in(page, self.owner)
                page.goto(self.url("core:analysis:browse", case_id=self.case.pk))
                expect(
                    page.get_by_role("link", name="Save to selection")
                ).to_have_count(0)
                self.capture_layouts(page, engine, "catalogue-owner")
                page.goto(self.url("core:analysis:processing", case_id=self.case.pk))
                expect(
                    page.locator("#processing-actions").get_by_role(
                        "link", name="Analyze evidence", exact=True
                    )
                ).to_be_visible()
                self.capture_layouts(page, engine, "processing-owner")
        self.assertEqual(self.db(AnalysisRun.objects.filter(case=self.case).count), 3)

    def test_unplaced_original_and_relative_claim_without_javascript(self):
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Unscheduled pickup",
            body="The pickup was moved to tomorrow.",
        )
        run, _ = start_run(
            self.owner, self.case.pk, "entities", [{"kind": "text", "id": str(note.pk)}]
        )
        process_run(run.pk)
        before = AnalysisRun.objects.filter(case=self.case).count()
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.goto(
                    self.url("core:evidence:chronology", case_id=self.case.pk)
                    + "?view=day"
                )
                link = page.get_by_role(
                    "link", name="Unplaced evidence and time claims"
                )
                link.focus()
                expect(link).to_be_focused()
                link.press("Enter")
                expect(
                    page.get_by_role(
                        "heading", name="Unplaced evidence and time claims"
                    )
                ).to_be_visible()
                claim = page.get_by_role("link", name="Relative date", exact=True)
                expect(page.get_by_text("tomorrow", exact=True)).to_be_visible()
                self.capture_layouts(page, engine, "unplaced")
                page.set_viewport_size({"width": 390, "height": 844})
                jump = page.get_by_role("navigation", name="Jump to section")
                jump.get_by_role("link", name=re.compile("Time claims")).press("Enter")
                expect(page.locator("#unplaced-dates")).to_be_focused()
                self.capture(page, engine, "unplaced-mobile-claims")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "unplaced-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "unplaced-forced-colors")
                page.emulate_media(forced_colors="none")
                claim.focus()
                expect(claim).to_be_focused()
                claim.press("Enter")
                finding = page.get_by_role("article", name="tomorrow", exact=True)
                expect(finding).to_be_visible()
                expect(finding).to_be_focused()
                page.get_by_role("link", name="Back to chronology").press("Enter")
                expect(claim).to_be_focused()
                original = page.locator(
                    "section[aria-labelledby='undated-heading']"
                ).get_by_role("link", name=note.title)
                original.press("Enter")
                expect(
                    page.get_by_role("heading", name=note.title, exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="Back to chronology").press("Enter")
                expect(original).to_be_focused()
                expect(claim).to_be_visible()
        self.assertEqual(
            self.db(AnalysisRun.objects.filter(case=self.case).count), before
        )

    def test_daily_timeline_navigation_and_source_without_javascript(self):
        colleague = Person.objects.create(case=self.case, first_name="Robin")
        alex = Person.objects.create(case=self.case, first_name="Alex")
        messages = [
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Market Hall visit",
                sender=sender,
                recipient=recipient,
                body=body,
                occurred_at=datetime(2026, 11, 15, 10, minute, tzinfo=UTC),
            )
            for minute, sender, recipient, body in (
                (15, alex, colleague, "Meet me at the north entrance of Market Hall."),
                (18, colleague, alex, "I will bring the delivery receipt."),
            )
        ]
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "sessions",
            [{"kind": "text-message", "id": str(message.pk)} for message in messages],
        )
        process_run(run.pk)
        session_id = run.result.findings.get().pk
        van = Vehicle.objects.create(case=self.case, make="Ford", model="Transit")
        for minute, address in ((30, "10 Harbour Road"), (50, "Market Hall")):
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=van,
                title="Delivery van position",
                address=address,
                observed_at=datetime(2026, 11, 15, 11, minute, tzinfo=UTC),
            )
        (generation,) = prepare_case_trips(self.owner, self.case.pk)
        for _ in range(2):
            process_trips(str(generation.pk), str(generation.token))
            generation.refresh_from_db()
        self.assertEqual(generation.status, "complete", generation.error_code)
        PersonLocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Market entrance sighting",
            person=colleague,
            address="North entrance, Market Hall",
            observed_at=datetime(2026, 11, 15, 13, 20, tzinfo=UTC),
        )
        PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Afternoon call",
            sender=colleague,
            recipient=self.person,
            occurred_at=datetime(2026, 11, 15, 16, 35, tzinfo=UTC),
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.goto(self.url("core:analysis:index", case_id=self.case.pk))
                page.get_by_role("link", name="Chronology", exact=True).press("Enter")
                expect(
                    page.get_by_role("heading", name="Daily timeline", exact=True)
                ).to_be_visible()
                date = page.get_by_label("Date", exact=True)
                expect(date).to_have_value("2026-11-16")
                expect(page).to_have_url(re.compile("day=2026-11-16"))
                page.get_by_role("link", name="Older dates", exact=True).press("Enter")
                expect(date).to_have_value("2026-11-15")
                page.get_by_role("link", name="Show UTC times").press("Enter")
                expect(date).to_have_value("2026-11-15")
                expect(page).to_have_url(re.compile("clock=utc"))
                self.capture_layouts(page, engine, "daily-timeline")
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator(".day-timeline").evaluate("list => list.scrollIntoView()")
                self.capture(page, engine, "daily-timeline-mobile-entries")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.evaluate("window.scrollTo(0, 0)")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "daily-timeline-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "daily-timeline-forced-colors")
                page.emulate_media(forced_colors="none")

                date.fill("2026-11-14")
                page.get_by_role("button", name="Go to date").press("Enter")
                expect(date).to_have_value("2026-11-14")
                expect(
                    page.get_by_text("No dated activity or collections on this day.")
                ).to_be_visible()
                page.get_by_role("link", name="Newer dates", exact=True).press("Enter")
                expect(date).to_have_value("2026-11-15")
                page.locator(f'a[href$="#instance-{session_id}"]').press("Enter")
                expect(page).to_have_url(re.compile(f"#instance-{session_id}$"))
                expect(page.get_by_text(messages[1].body, exact=True)).to_be_visible()
                page.go_back()
                message_link = page.locator(f'a[href$="#message-{self.message.pk}"]')
                message_link.press("Enter")
                expect(page).to_have_url(re.compile(f"#message-{self.message.pk}$"))
                self.assertEqual(
                    parse_qs(urlsplit(page.url).query)["message"],
                    [str(self.message.pk)],
                )
                page.get_by_role("link", name="Back to daily timeline").press("Enter")
                expect(message_link).to_be_focused()
                expect(date).to_have_value("2026-11-15")
                page.get_by_role("link", name="Newer dates", exact=True).press("Enter")
                expect(date).to_have_value("2026-11-16")
                source = reverse(
                    "core:evidence:detail",
                    args=(self.case.pk, "text-message", self.message.pk),
                )
                link = page.locator(f'a[href^="{source}"]')
                link.focus()
                expect(link).to_be_focused()
                link.press("Enter")
                expect(page).to_have_url(re.compile(re.escape(source)))
                page.get_by_role("link", name="Back to daily timeline").press("Enter")
                expect(link).to_be_focused()
                expect(date).to_have_value("2026-11-16")
                page.get_by_role("link", name="Recorded chronology", exact=True).press(
                    "Enter"
                )
                summary = page.locator("summary").filter(has_text="Filter chronology")
                expect(summary).to_contain_text("2026-11-16")
                expect(summary).to_contain_text("Reported events")
                expect(
                    page.get_by_text("No reported events for this day.")
                ).to_be_visible()
                page.get_by_role("link", name="Show acquisition times").press("Enter")
                expect(summary).to_contain_text("Acquisition times")
                expect(page).to_have_url(re.compile("clock=utc"))
                expect(page.locator(".record-row")).to_contain_text("Collected")
                self.capture(page, engine, "chronology-collected")
                link.press("Enter")
                page.get_by_role("link", name="Back to chronology").press("Enter")
                expect(link).to_be_focused()

    def test_daily_timeline_scrolls_between_days_and_opens_the_exact_date(self):
        for day in (16, 20):
            for minute in range(15):
                TextEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.owner,
                    title=f"Collection on the {day} at minute {minute}",
                    body=f"Synthetic collected text for November {day}, {minute}.",
                    collected_at=datetime(2026, 11, day, 13, minute, tzinfo=UTC),
                )

        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, self.viewer)
                url = self.url("core:evidence:chronology", case_id=self.case.pk)
                page.goto(f"{url}?view=day&clock=utc")
                date = page.get_by_label("Date", exact=True)
                days = page.locator("[data-timeline-day]")
                latest_day = page.locator('[data-timeline-day="2026-11-20"]')
                earlier_day = page.locator('[data-timeline-day="2026-11-16"]')
                empty_day = page.locator('[data-timeline-day="2026-11-18"]')
                expect(date).to_have_value("2026-11-20")
                expect(days).to_have_count(1)
                expect(
                    page.get_by_role("link", name="Older dates", exact=True)
                ).to_be_hidden()
                page.locator(
                    '[data-timeline-edge="older"]'
                ).scroll_into_view_if_needed()
                expect(earlier_day).to_be_attached()
                expect(days.first).to_have_attribute("data-timeline-day", "2026-11-20")
                expect(days.nth(1)).to_have_attribute("data-timeline-day", "2026-11-16")
                expect(empty_day).to_have_count(0)
                earlier_day.evaluate("section => section.scrollIntoView()")
                expect(page).to_have_url(re.compile(r"day=2026-11-16"))
                expect(page).to_have_url(re.compile(r"clock=utc"))
                self.capture(page, engine, "daily-timeline-scrolled")
                target = f"{url}?start=2026-11-16&end=2026-11-16&clock=utc"
                expect(
                    page.get_by_role("link", name="Recorded chronology")
                ).to_have_attribute("href", target)
                expect(
                    page.get_by_role("link", name="Activity calendar")
                ).to_have_attribute(
                    "href", re.compile(r"view=calendar&day=2026-11-16&clock=utc")
                )
                earlier_day.get_by_role(
                    "link", name="Recorded events for 16 November 2026"
                ).click()
                expect(page).to_have_url(target)
                page.get_by_role("link", name="Daily timeline").click()
                expect(date).to_have_value("2026-11-16")
                expect(page).to_have_url(re.compile(r"clock=utc"))

                page.goto(f"{url}?view=day&day=2026-11-20&clock=utc")
                date.focus()
                date.fill("2026-11-18")
                expect(empty_day.get_by_role("heading")).to_have_text(
                    "Wednesday, 18 November 2026"
                )
                expect(
                    empty_day.get_by_text(
                        "No dated activity or collections on this day."
                    )
                ).to_be_visible()
                expect(page).to_have_url(re.compile(r"day=2026-11-18"))
                expect(date).to_be_focused()
                page.get_by_role("button", name="Go to date").focus()

                date.fill("2026-11-16")
                expect(earlier_day.get_by_role("heading")).to_have_text(
                    "Monday, 16 November 2026"
                )
                expect(page).to_have_url(re.compile(r"day=2026-11-16"))
                expect(earlier_day.locator("time").first).to_have_text(
                    re.compile(r"\bUTC$")
                )
                expect(date).to_be_focused()
                page.mouse.move(650, 380)
                page.mouse.wheel(0, -400)
                expect(latest_day).to_be_attached()
                expect(days.first).to_have_attribute("data-timeline-day", "2026-11-20")
                latest_day.evaluate("section => section.scrollIntoView()")
                expect(date).to_have_value("2026-11-20")
                page.go_back()
                expect(page).to_have_url(re.compile(r"day=2026-11-18"))
                expect(date).to_have_value("2026-11-18")
                expect(empty_day.get_by_role("heading")).to_be_visible()
                date.focus()
                date.press("ArrowUp")
                edited_date = date.input_value()
                self.assertNotEqual(edited_date, "2026-11-18")
                expect(page).to_have_url(re.compile(f"day={re.escape(edited_date)}"))
                expect(date).to_be_focused()

    def test_missing_timeline_page_rechecks_case_before_discarding_the_reader(self):
        url = self.url("core:evidence:chronology", case_id=self.case.pk)
        activity = self.url("cases:activity", case_id=self.case.pk)
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, self.viewer)
                missing = []

                def missing_page(route, request, seen=missing):
                    if request.resource_type != "fetch":
                        route.continue_()
                    else:
                        seen.append(request.url)
                        route.fulfill(status=404)

                page.route(f"{url}?**", missing_page)
                with page.expect_request(
                    lambda req, seen=missing: bool(seen) and req.url == activity
                ) as recheck:
                    page.goto(f"{url}?view=day&day=2026-11-16")
                    edge = page.locator('[data-timeline-edge="older"]')
                    edge.scroll_into_view_if_needed()
                    expect(
                        edge.get_by_role("link", name="Older dates", exact=True)
                    ).to_be_visible()
                self.assertEqual(recheck.value.response().status, 200)
                expect(page.locator("[data-timeline-day]")).to_have_count(1)

    def test_denied_timeline_fetch_clears_the_private_page(self):
        url = self.url("core:evidence:chronology", case_id=self.case.pk)
        for engine in self.engines:
            for status in (403, 302, 404):
                with (
                    self.subTest(engine=engine, status=status),
                    self.browser_page(engine) as (_, page),
                ):
                    self.sign_in(page, self.viewer)

                    def deny(route, request, status=status):
                        if request.resource_type != "fetch":
                            route.continue_()
                        elif status == 302:
                            # Django redirects requests for the default day.
                            route.continue_(url=f"{url}?view=day")
                        else:
                            route.fulfill(
                                status=status, headers={"X-Pandect-Session": "changed"}
                            )

                    page.route(f"{url}?**", deny)
                    page.goto(f"{url}?view=day&day=2026-11-16")
                    expect(
                        page.get_by_role(
                            "heading", name="Your session or access changed"
                        )
                    ).to_be_focused()
                    expect(page.locator("[data-timeline-day]")).to_have_count(0)

    def test_failed_daily_timeline_scroll_recovers_with_full_page_navigation(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, self.viewer)
                url = self.url("core:evidence:chronology", case_id=self.case.pk)

                def fail_fetch(route):
                    if route.request.resource_type == "fetch":
                        route.abort()
                    else:
                        route.continue_()

                page.route(f"{url}?**", fail_fetch)
                page.goto(f"{url}?view=day&day=2026-11-16")
                edge = page.locator('[data-timeline-edge="older"]')
                edge.scroll_into_view_if_needed()
                link = edge.get_by_role("link", name="Older dates", exact=True)
                expect(link).to_be_visible()
                expect(page.locator("[data-timeline-day]")).to_have_count(1)
                link.press("Enter")
                expect(page).to_have_url(re.compile(r"day=2026-11-15"))
                expect(
                    page.get_by_role("heading", name="Sunday, 15 November 2026")
                ).to_be_visible()

    def test_retry_all_failed_checks_with_keyboard_and_no_javascript(self):
        url = self.url("core:analysis:processing", case_id=self.case.pk)
        running_source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Harbour dispatch log",
            body="Synthetic note for an in-progress check.",
        )
        running, _ = start_run(
            self.owner,
            self.case.pk,
            "entities",
            [{"kind": "text", "id": str(running_source.pk)}],
        )
        AnalysisRun.objects.filter(pk=running.pk).update(
            status=AnalysisRun.Status.RUNNING, stage=AnalysisRun.Stage.PUBLICATION
        )
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Fleet tracker export ready for review",
            file=SimpleUploadedFile("locations.csv", b"Synthetic location CSV"),
        )
        VehicleLocationImport.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            document=document,
            timezone="UTC",
            status="review",
        )
        for engine in self.engines:
            prior, _ = start_run(
                self.owner,
                self.case.pk,
                "entities",
                [{"kind": "text", "id": str(self.note.pk)}],
                batch=self.batch,
            )
            AnalysisRun.objects.filter(pk=prior.pk).update(
                status=AnalysisRun.Status.FAILED
            )
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.goto(url)
                expect(
                    page.get_by_role("link", name="Review failed checks")
                ).to_be_visible()
                expect(
                    page.get_by_role("button", name="Retry eligible failed checks")
                ).to_have_count(0)
                pending = page.get_by_role("region", name="Needs review", exact=True)
                expect(
                    pending.get_by_role("link", name=re.compile("View import$"))
                ).to_be_visible()
                page.evaluate("document.documentElement.style.zoom = '4'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"),
                    page.evaluate("document.documentElement.clientWidth") + 1,
                )

            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                retry = page.get_by_role("button", name="Retry eligible failed checks")
                self.sign_in(page)
                page.goto(url)
                self.capture_layouts(page, engine, "processing-states")
                overview = page.get_by_role("navigation", name="Processing overview")
                widths = []
                panels = []
                for state, anchor, actions in (
                    ("Needs review", "review-heading", ("Review import",)),
                    ("Waiting", "pending-heading", ("View details",)),
                    ("Processing", "in-progress-heading", ("View progress",)),
                    ("Finished", "completed-heading", ("View result",)),
                    ("Failed", "needs-attention-heading", ("Review failure",)),
                ):
                    jump = overview.get_by_role("link", name=re.compile(rf"^{state}\b"))
                    hit_area = jump.bounding_box()
                    widths.append(hit_area["width"])
                    self.assertGreaterEqual(hit_area["height"], 44)
                    jump.focus()
                    expect(jump).to_be_focused()
                    jump.press("Enter")
                    expect(page).to_have_url(f"{url}#{anchor}")
                    panel = page.get_by_role("region", name=state, exact=True)
                    expect(
                        panel.get_by_role("heading", name=state, level=2)
                    ).to_be_in_viewport()
                    for action in actions:
                        expect(
                            panel.get_by_role(
                                "link", name=re.compile(f"{action}$")
                            ).first
                        ).to_be_visible()
                    panels.append(panel.bounding_box())
                    self.capture(page, engine, f"processing-state-{state.lower()}")
                self.assertLessEqual(max(widths) - min(widths), 1)
                for panel in panels[1:]:
                    self.assertAlmostEqual(panel["x"], panels[0]["x"], delta=1)
                    self.assertAlmostEqual(panel["width"], panels[0]["width"], delta=1)
                expect(
                    page.get_by_role("region", name="Processing", exact=True)
                ).to_contain_text("Saving results")
                page.goto(url + "?status=failed#processing-history")
                failed = page.get_by_role("region", name="Failed", exact=True)
                self.capture_layouts(
                    page, engine, "retry-failed-checks", section=failed
                )
                self.assertGreaterEqual(retry.bounding_box()["height"], 44)
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                retry.focus()
                expect(retry).to_be_focused()
                self.capture(page, engine, "retry-failed-checks-dark-focus")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "retry-failed-checks-forced-colors")
                retry.press("Enter")
                expect(
                    page.get_by_text("Failed check retries requested.")
                ).to_be_visible()
                expect(
                    page.get_by_text("Retries are being queued", exact=True)
                ).to_be_visible()
                expect(retry).to_have_count(0)
                batch_id = parse_qs(urlsplit(page.url).query)["batch"][0]
                self.db(prepare_case_analysis_batch, UUID(batch_id))
                page.reload()
                expect(page.locator("#processing-history")).to_contain_text(
                    "1 reviewed · 1 queued"
                )
                expect(retry).to_have_count(0)
                retried = self.db(AnalysisRun.objects.get, previous_run=prior)
                self.assertEqual(retried.batch_id, self.batch.pk)

    def test_inspect_literal_wording_differences_and_return_to_the_same_page(self):
        records = []
        for title, opening, unit in (
            (
                "Dispatch ledger",
                "The duty officer did not approve the transfer of $600 on 12 April.",
                "kg",
            ),
            (
                "Harbour report",
                "The duty officer did approve the transfer of €900 on 14 April.",
                "g",
            ),
        ):
            lines = [opening] + [
                f"The receiving clerk counted {n + 10} crates at the loading bay "
                "before the afternoon shift."
                for n in range(90)
            ]
            lines.extend(
                f"Batch {n} has a recorded weight of 50 {unit}." for n in range(10)
            )
            records.append(
                TextEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.owner,
                    title=title,
                    body="\n".join(lines),
                )
            )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "source_dependence",
            [{"kind": "text", "id": str(record.pk)} for record in records],
        )
        process_run(run.pk)
        url = self.url("core:analysis:detail", case_id=self.case.pk, run_id=run.pk)
        for engine in self.engines:
            for javascript in (True, False):
                with (
                    self.subTest(engine=engine, javascript=javascript),
                    self.browser_page(engine, java_script_enabled=javascript) as (
                        _,
                        page,
                    ),
                ):
                    self.authenticate(page, self.viewer)
                    page.goto(url)
                    expect(
                        page.get_by_role("heading", name="Shared wording", exact=True)
                    ).to_be_visible()
                    expect(
                        page.get_by_role("button", name="Save decision")
                    ).to_have_count(0)
                    heading = page.locator("#differences-heading")
                    expect(heading).to_be_visible()
                    expect(page.locator("#difference-1 mark")).to_have_text("not")
                    expect(page.locator("#difference-2 mark")).to_have_text(
                        ["$600", "€900"]
                    )
                    if javascript:
                        self.capture(page, engine, "wording-report")
                    page.get_by_role("link", name="View differences (13)").press(
                        "Enter"
                    )
                    expect(heading).to_be_focused()
                    if javascript:
                        for theme in ("light", "dark"):
                            page.emulate_media(
                                color_scheme=theme, reduced_motion="reduce"
                            )
                            self.capture_layouts(
                                page, engine, f"wording-{theme}", section=heading
                            )
                        page.emulate_media(forced_colors="active")
                        heading.evaluate("element => element.scrollIntoView()")
                        self.capture(page, engine, "wording-forced")
                        page.emulate_media(forced_colors="none")
                    else:
                        page.set_viewport_size({"width": 390, "height": 844})
                    if javascript:
                        page.get_by_role("link", name="Next differences").press("Enter")
                    else:
                        page.locator("#difference-page").fill("2")
                        page.get_by_role("button", name="Go to page").press("Enter")
                    row = page.locator("#difference-13")
                    expect(row).to_be_visible()
                    expect(row.locator("mark")).to_have_text(["kg", "g"])
                    for name, unit in (
                        ("Dispatch ledger", "kg"),
                        ("Harbour report", "g"),
                    ):
                        row.get_by_role("link", name=re.compile(name)).press("Enter")
                        expect(page.locator("#cited-passage")).to_have_text(unit)
                        page.get_by_role("link", name="Back to difference").press(
                            "Enter"
                        )
                        expect(row).to_be_focused()

    def test_review_source_independence_with_keyboard_and_no_javascript(self):
        passage = "The night ferry was diverted to the west dock"
        for name in ("Wire release", "Morning edition"):
            DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=name,
                source=name,
                file=SimpleUploadedFile(f"{name}.txt", passage.encode()),
            )
        for name, body in (
            ("Harbour report", passage),
            ("Local report", f"Update. {passage}."),
        ):
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=name,
                body=body,
            )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page)
                page.goto(self.url("core:analysis:create", case_id=self.case.pk))
                page.get_by_role("link", name="Check source independence").press(
                    "Enter"
                )
                for name in (
                    "Wire release",
                    "Morning edition",
                    "Harbour report",
                    "Local report",
                ):
                    choice = page.get_by_role("checkbox", name=name)
                    choice.focus()
                    expect(choice).to_be_focused()
                    choice.press("Space")
                    expect(choice).to_be_checked()
                page.get_by_role("button", name="Start analysis").press("Enter")
                page.wait_for_url(re.compile(r"/analysis/[0-9a-f-]{36}/$"))
                self.db(process_run, UUID(page.url.rstrip("/").split("/")[-1]))
                page.reload()
                expect(
                    page.get_by_role("link", name="Matching file bytes")
                ).to_be_visible()
                self.capture_layouts(page, engine, "source-pairs")
                page.get_by_role("link", name="Shared wording", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Shared source review")
                ).to_be_visible()
                page.get_by_role("link", name="Local report", exact=True).press("Enter")
                expect(page.locator("#cited-passage")).to_have_text(passage)
                page.get_by_role("link", name="Back to finding").press("Enter")
                decision = page.get_by_role("radio", name="Reject a shared source")
                decision.press("Space")
                page.get_by_role("button", name="Save decision").press("Enter")
                expect(page.get_by_role("alert")).to_contain_text(
                    "Evidence for this decision"
                )
                expect(decision).to_be_checked()
                reason = page.get_by_label("Evidence for this decision")
                reason.fill("Both authors used the standard header.")
                reason.focus()
                expect(reason).to_be_focused()
                self.capture_layouts(
                    page,
                    engine,
                    "source-review",
                    section=page.locator("#source-review-heading"),
                )
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "source-review-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "source-review-forced-colors")
                page.get_by_role("button", name="Save decision").press("Enter")
                expect(page.get_by_text("Source review saved.")).to_be_visible()
                expect(page.get_by_text("Rejected", exact=True)).to_be_visible()

    def test_account_returns_to_paged_preparation_history(self):
        CaseAnalysisBatch.objects.bulk_create(
            [
                CaseAnalysisBatch(
                    case=self.case, requested_by=self.owner, status="complete"
                )
                for _ in range(11)
            ]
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
                    self.sign_in(page, self.viewer)
                    page.goto(
                        self.url("core:analysis:processing", case_id=self.case.pk)
                    )
                    page.get_by_role("link", name="History", exact=True).press("Enter")
                    section = page.locator("#batch-history")
                    section.locator("summary").press("Enter")
                    section.get_by_role("link", name="Next", exact=True).press("Enter")
                    pager = section.get_by_role("navigation", name="Batch pages")
                    expect(pager).to_contain_text("Page 2 of 2")
                    first_batch = section.locator(
                        ".analysis-history-row"
                    ).first.get_attribute("href")
                    page.get_by_role("link", name="Account ·").press("Enter")
                    page.get_by_role("link", name="Back to case", exact=True).press(
                        "Enter"
                    )
                    expect(section).to_have_attribute("open", "")
                    expect(pager).to_contain_text("Page 2 of 2")
                    expect(
                        section.locator(".analysis-history-row").first
                    ).to_have_attribute("href", first_batch)

    def test_processing_history_filters_are_reachable_with_only_active_work(self):
        case = Case.objects.create(owner=self.owner, name="Synthetic active case")
        source = TextEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Synthetic source " + "LongReference" * 12,
            body="Contact processing@example.test.",
        )
        start_run(
            self.owner,
            case.pk,
            "entities",
            [{"kind": "text", "id": str(source.pk)}],
        )
        url = self.url("core:analysis:processing", case_id=case.pk)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(url)
                self.capture_layouts(page, engine, "processing-activity")
                page.get_by_role("link", name="History", exact=True).press("Enter")
                expect(page).to_have_url(url + "?history=1#processing-history")
                filters = page.get_by_role("form", name="Filter processing history")
                expect(filters).to_be_visible()
                filters.get_by_label("Status", exact=True).select_option("queued")
                filters.get_by_role("button", name="Filter history").press("Enter")
                history = page.locator("#processing-history")
                expect(history).to_contain_text("1 matching check")
                expect(
                    history.get_by_role("link", name=re.compile(source.title))
                ).to_be_visible()
                self.capture_layouts(
                    page, engine, "processing-history", section=history
                )
                history.get_by_role("link", name="Clear filters").press("Enter")
                expect(history).to_contain_text("No finished checks yet.")

    def test_processing_shows_large_message_batch_preparation_without_javascript(self):
        AnalysisRun.objects.filter(case=self.case, status="queued").update(
            status="cancelled"
        )
        batch = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=self.owner,
            scope={"type": "messages", "automatic": True, "source_count": 10_001},
            processed_sources=25,
            queued_runs=23,
        )
        AnalysisRun.objects.bulk_create(
            AnalysisRun(
                case=self.case,
                requested_by=self.owner,
                operation="entities",
                method_version=OPERATIONS["entities"].version,
                inputs=[{"kind": "text-message", "evidence_id": str(self.message.pk)}],
                batch=batch,
            )
            for _ in range(batch.queued_runs)
        )
        url = self.url("core:analysis:processing", case_id=self.case.pk)
        progress = "25 of 10,001 imported messages prepared · 23 checks created"
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.goto(url)
                overview = page.get_by_role("navigation", name="Processing overview")
                queued = overview.get_by_role("link", name="Waiting 24", exact=True)
                expect(queued).to_be_visible()
                preparation = page.get_by_role(
                    "link", name=re.compile(r"^Message analysis\b.*View progress$")
                )
                expect(preparation).to_contain_text(progress)
                expect(preparation).to_contain_text("Queued or preparing")
                self.capture_layouts(page, engine, "processing-message-preparation")
                page.set_viewport_size({"width": 390, "height": 844})
                preparation.focus()
                expect(preparation).to_be_focused()
                preparation.press("Enter")
                expect(page).to_have_url(f"{url}?batch={batch.pk}#processing-history")
                expect(page.locator("#processing-batch-progress")).to_contain_text(
                    progress
                )

    def test_processing_analysis_run_breakdown_without_javascript(self):
        saved_runs = {
            "style_profiles": 7,
            "style_change": 3,
            "copied_text": 3,
            "text_topics": 5,
            "comm_patterns": 1,
        }
        AnalysisRun.objects.bulk_create(
            AnalysisRun(
                case=self.case,
                requested_by=self.owner,
                operation=operation,
                method_version=OPERATIONS[operation].version,
                inputs=[{"kind": "text-message", "evidence_id": str(self.message.pk)}],
                status=AnalysisRun.Status.COMPLETE,
            )
            for operation, count in saved_runs.items()
            for _ in range(count)
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.goto(self.url("core:analysis:processing", case_id=self.case.pk))
                page.get_by_role("link", name="History", exact=True).press("Enter")
                counts = page.locator("#processing-analysis-runs")
                expect(counts.get_by_text("21 saved runs", exact=True)).to_be_visible()
                expect(counts.locator("dt:visible")).to_have_count(0)
                disclosure = counts.locator("#processing-run-counts > summary")
                additional_method = counts.get_by_text(
                    "Inspect message timing", exact=True
                )
                expect(additional_method).to_be_hidden()
                disclosure.focus()
                expect(disclosure).to_be_focused()
                disclosure.press("Enter")
                expect(additional_method).to_be_visible()
                expect(counts.locator("dt:visible")).to_have_count(6)
                self.capture_layouts(
                    page, engine, "processing-analysis-runs", section=counts
                )
                disclosure.press("Space")
                expect(additional_method).to_be_hidden()
                page.set_viewport_size({"width": 390, "height": 844})
                counts.evaluate("element => element.scrollIntoView()")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "processing-analysis-runs-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "processing-analysis-runs-forced-colors")
