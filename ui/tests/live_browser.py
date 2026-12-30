"""Explicit browser journeys for progress fragments, using isolated PostgreSQL."""

from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import call, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from playwright.sync_api import expect

from cases.models import Case, CaseMembership
from config.tests.browser_base import BrowserTestCase
from core.analysis.graph import FINDINGS_PER_PAGE
from core.analysis.graph_groups import PAGE_SIZE
from core.analysis.operations import OPERATIONS
from core.analysis.services import start_run
from core.analysis.tests.test_graph_live import publish as publish_graph_result
from core.analysis.worker import process_run
from core.case_search import cloudflare, lifecycle, material
from core.case_search.tests.fixtures import CONFIG, indexed
from core.models import (
    AnalysisRun,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchSource,
)
from document.models import DocumentEvidence
from geo.models import PointOfInterest, VehicleLocationEvidence, VehicleLocationImport
from geo.tests.testing import csv_content
from geo.trip_jobs import process_trips
from geo.trip_processing import prepare_case_trips
from geo.vehicle_import_jobs import enqueue_preparation, process_import
from people.models import Person
from phone.models import CallHistoryImport, CallImportSource
from phone.tests.test_imessage_views import message_csv
from text.models import TextEvidence
from vehicle.models import Vehicle


class LiveUpdatesBrowserTests(BrowserTestCase):
    artifact_subdirectory = "live-updates"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("live-owner")
        self.viewer = self.make_user("live-viewer")
        self.case = Case.objects.create(owner=self.owner, name="Synthetic live case")
        CaseMembership.objects.create(case=self.case, user=self.viewer, role="viewer")
        self.source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic live source",
            body="Contact live@example.test about the proposed meeting.",
        )

    def queue(self):
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "entities",
            [{"kind": "text", "id": str(self.source.pk)}],
        )
        return run.pk

    def test_push_connection_survives_navigation_and_reconciles_on_reconnect(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, use_event_source=True) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.add_init_script(
                    """window.caseStreams = [];
                    window.EventSource = class extends EventTarget {
                        static OPEN = 1;
                        static CLOSED = 2;
                        constructor(url) {
                            super();
                            this.url = new URL(url, location.href).href;
                            window.caseStreams.push(this);
                            queueMicrotask(() => this.resume());
                        }
                        resume() { this.readyState = 1; this.onopen?.(); }
                        interrupt() { this.readyState = 0; this.onerror?.(); }
                        close() { this.readyState = 2; }
                    };"""
                )
                page.goto(self.url("core:analysis:index", case_id=self.case.pk))
                page.evaluate("window.initialStream = window.caseStreams[0]")
                page.get_by_role("link", name="Evidence", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Evidence", exact=True, level=1)
                ).to_be_visible()
                self.assertTrue(
                    page.evaluate(
                        "window.caseStreams.length === 1 && "
                        "window.initialStream === window.caseStreams[0]"
                    )
                )
                page.wait_for_load_state("networkidle")
                snapshots = []
                activity = self.url("cases:activity", case_id=self.case.pk)
                page.on(
                    "request",
                    lambda request, seen=snapshots, url=activity: (
                        seen.append(request) if request.url == url else None
                    ),
                )
                page.clock.install()
                page.clock.fast_forward(31000)
                self.assertEqual(snapshots, [])
                run = self.db(self.queue)
                page.evaluate("""for (let i = 0; i < 5; i++) {
                    window.initialStream.dispatchEvent(new Event('change'));
                }""")
                badge = page.locator("#processing-activity-count")
                expect(badge).to_have_text("1 queued")
                processing = page.get_by_role("link", name="Processing", exact=True)
                expect(processing).to_have_accessible_description("1 queued")
                self.assertEqual(len(snapshots), 1)
                page.evaluate("window.initialStream.interrupt()")
                self.db(process_run, run)
                # There was no change signal while the browser was disconnected.
                page.evaluate("window.initialStream.resume()")
                expect(badge).to_be_hidden()
                expect(processing).to_have_accessible_description("")
                self.assertEqual(len(snapshots), 2)

    def test_results_and_findings_update_without_navigation(self):
        for engine in self.engines:
            for name in ("core:analysis:detail", "core:evidence:detail"):
                run_id = self.queue()
                with (
                    self.subTest(engine=engine, screen=name),
                    self.browser_page(engine) as (_, page),
                ):
                    self.sign_in(page)
                    kwargs = {"case_id": self.case.pk}
                    if name == "core:analysis:detail":
                        kwargs["run_id"] = run_id
                        region = page.locator("#analysis-result")
                    else:
                        kwargs |= {"kind": "text", "evidence_id": self.source.pk}
                        region = page.locator("#evidence-findings")
                    page.goto(self.url(name, **kwargs) + "?state=all")
                    page.evaluate("window.liveSentinel = 42")
                    progress = (
                        region
                        if name == "core:analysis:detail"
                        else page.locator("#evidence-findings-progress")
                    )
                    expect(progress).to_have_attribute("data-live-poll", "true")
                    expect(page.locator("[data-live-refresh]")).to_be_hidden()
                    self.db(process_run, run_id)
                    expect(progress).to_have_attribute(
                        "data-live-poll", "false", timeout=15000
                    )
                    expect(region).to_contain_text("live@example.test")
                    self.assertEqual(page.evaluate("window.liveSentinel"), 42)

                    self.assertTrue(page.url.endswith("?state=all"))
                    if name == "core:analysis:detail":
                        # Unrelated work updates only the badge on a saved result.
                        fragment_requests = []
                        page.on(
                            "request",
                            lambda req, seen=fragment_requests: (
                                seen.append(req.url)
                                if req.headers.get("x-pandect-live") == "1"
                                else None
                            ),
                        )
                        other = self.db(self.queue)
                        page.evaluate(
                            "document.dispatchEvent(new Event('visibilitychange'))"
                        )
                        expect(page.locator("#processing-activity-count")).to_have_text(
                            "1 queued"
                        )
                        page.wait_for_load_state("networkidle")
                        self.assertEqual(fragment_requests, [])
                        self.db(process_run, other)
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
                        self.capture(page, engine, f"{name.rsplit(':', 2)[1]}-{width}")
                    page.evaluate("document.documentElement.style.fontSize = '200%'")
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 321
                    )
                    self.capture(page, engine, "live-large-text")
                    page.evaluate("document.documentElement.style.fontSize = ''")
                    page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                    self.capture(page, engine, "live-dark")
                    page.emulate_media(color_scheme="light", forced_colors="active")
                    self.capture(page, engine, "live-forced-colors")
                    if name == "core:evidence:detail":
                        more = self.open_evidence_panel(page, "more")
                        rerun = more.get_by_role(
                            "button", name="Run checks again", exact=True
                        )
                        expect(rerun).to_be_visible()
                        self.assertGreaterEqual(rerun.bounding_box()["height"], 44)
                        self.capture(page, engine, "live-rerun-action")

    @override_settings(PANDECT_MAP_TILE_URL="")
    def test_trip_summaries_update_and_keep_the_map_in_place(self):
        def prepare():
            vehicle = Vehicle.objects.create(case=self.case, model="Synthetic live van")
            for index in range(2):
                VehicleLocationEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.owner,
                    title=f"Synthetic position {index}",
                    vehicle=vehicle,
                    latitude=43,
                    longitude=-79 + index,
                    observed_at=datetime(2026, 11, 1, 12, tzinfo=UTC)
                    + timedelta(minutes=10 * index),
                )
            generation = prepare_case_trips(
                self.owner, self.case.pk, vehicle_ids=[vehicle.pk]
            )[0]
            return vehicle, generation

        def finish(generation):
            for _ in range(10):
                process_trips(str(generation.pk), str(generation.token))
                generation.refresh_from_db()
                if generation.status == "complete":
                    return
            self.fail("Synthetic trip generation did not finish")

        for engine in self.engines:
            for screen in ("map", "vehicle"):
                vehicle, generation = prepare()
                with (
                    self.subTest(engine=engine, screen=screen),
                    self.browser_page(engine) as (_, page),
                ):
                    self.sign_in(page)
                    if screen == "map":
                        url = (
                            self.url("geo:case_map", case_id=self.case.pk)
                            + f"?vehicle_id={vehicle.pk}"
                        )
                        region_id = "map-progress"
                    else:
                        url = self.url(
                            "vehicle:detail",
                            case_id=self.case.pk,
                            vehicle_id=vehicle.pk,
                        )
                        region_id = "vehicle-trips"
                    page.goto(url)
                    page.evaluate(
                        "window.liveSentinel = 42; "
                        "window.liveMap = document.querySelector('[data-case-map]')"
                    )
                    self.db(finish, generation)
                    expect(page.locator(f"#{region_id}")).to_have_attribute(
                        "data-live-poll", "false", timeout=15000
                    )
                    if screen == "map":
                        expect(page.locator(".trip-list")).to_contain_text(
                            "Synthetic live van"
                        )
                        expect(page.locator("#map-preview")).to_contain_text(
                            "Synthetic live van"
                        )
                        expect(page.locator("[data-case-map]")).to_have_attribute(
                            "data-trip-sources", "2", timeout=15000
                        )
                        expect(page.locator(".case-map-endpoint")).to_have_count(2)
                    else:
                        expect(
                            page.get_by_role(
                                "link", name="Inspect trip · 2 observations"
                            ).first
                        ).to_be_visible()
                    self.assertEqual(page.evaluate("window.liveSentinel"), 42)
                    if screen == "map":
                        self.assertTrue(
                            page.evaluate(
                                "window.liveMap === "
                                "document.querySelector('[data-case-map]')"
                            )
                        )

    def test_processing_keeps_filters_focus_and_open_disclosures(self):
        AnalysisRun.objects.bulk_create(
            AnalysisRun(
                case=self.case,
                requested_by=self.owner,
                operation=operation,
                method_version=OPERATIONS[operation].version,
                inputs=[{"kind": "text", "evidence_id": str(self.source.pk)}],
                status=AnalysisRun.Status.COMPLETE,
            )
            for operation in (
                "entities",
                "style_profiles",
                "style_change",
                "copied_text",
                "text_topics",
                "content_events",
            )
        )
        saved_runs = AnalysisRun.objects.filter(case=self.case).count()
        for engine in self.engines:
            with self.subTest(engine=engine), ExitStack() as stack:
                run_id = self.queue()
                stack.callback(AnalysisRun.objects.filter(pk=run_id).delete)
                _, page = stack.enter_context(self.browser_page(engine))
                self.authenticate(page)
                page.goto(
                    self.url("core:analysis:processing", case_id=self.case.pk)
                    + "?status=queued"
                )
                overview = page.get_by_role("navigation", name="Processing overview")
                state_links = overview.get_by_role("link")
                counts_by_state = state_links.locator("strong")
                expect(state_links.locator("span")).to_have_text(
                    ["Needs review", "Waiting", "Processing", "Finished", "Failed"]
                )
                expect(counts_by_state).to_have_text(
                    ["0", "1", "0", str(saved_runs), "0"]
                )
                self.capture(page, engine, "processing-overview")
                counts = page.locator("#processing-analysis-runs")
                expect(
                    counts.get_by_text(f"{saved_runs} saved runs", exact=True)
                ).to_be_visible()
                breakdown = counts.locator("#processing-run-counts")
                breakdown.locator("summary").press("Enter")
                expect(breakdown).to_have_attribute("open", "")
                history = page.locator("#processing-history")
                filters = history.get_by_role("form", name="Filter processing history")
                expect(filters).to_be_visible()
                field = filters.get_by_label("Status", exact=True)
                field.select_option("complete")
                field.focus()
                self.db(
                    AnalysisRun.objects.filter(pk=run_id).update,
                    status="running",
                    stage=AnalysisRun.Stage.PUBLICATION,
                )
                expect(page.locator("#processing-active")).to_contain_text(
                    "Saving results", timeout=15000
                )
                expect(counts_by_state).to_have_text(
                    ["0", "0", "1", str(saved_runs), "0"]
                )
                expect(field).to_be_focused()
                expect(field).to_have_value("complete")
                expect(history).to_have_attribute("open", "")
                self.db(AnalysisRun.objects.filter(pk=run_id).update, status="queued")
                self.db(process_run, run_id)
                expect(page.locator("#processing-activity")).to_have_attribute(
                    "data-live-poll", "false", timeout=15000
                )
                expect(
                    counts.get_by_text(f"{saved_runs + 1} saved runs", exact=True)
                ).to_be_visible()
                expect(counts_by_state).to_have_text(
                    ["0", "0", "0", str(saved_runs + 1), "0"]
                )
                expect(breakdown).to_have_attribute("open", "")
                expect(history).to_have_attribute("open", "")
                expect(field).to_be_focused()
                expect(field).to_have_value("complete")
                completed = page.get_by_role("region", name="Finished", exact=True)
                result = completed.locator(f'a[href*="{run_id}"]')
                refresh = page.get_by_role(
                    "link", name="Show updated processing history"
                )
                expect(refresh).to_be_visible()
                expect(result).to_have_count(0)
                refresh.press("Enter")
                expect(result).to_contain_text("View result")

    @override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
    def test_search_index_progress_updates_in_the_open_disclosure(self):
        self.case.external_ai_enabled = True
        self.case.external_analysis_approval = {
            "hosted_search": cloudflare.destination()
        }
        self.case.save(
            update_fields=["external_ai_enabled", "external_analysis_approval"]
        )
        for engine in self.engines:
            index = HostedSearchIndex.objects.create(
                case_key=self.case.pk,
                revision=self.case.external_ai_revision,
                account=CONFIG["account"],
                namespace=CONFIG["namespace"],
                provisioned=True,
            )
            source = HostedSearchSource.objects.create(
                index=index, surface="original", kind="text", source_key=self.source.pk
            )
            lifecycle.prepare_window(self.case, source)
            item = HostedSearchItem.objects.get(source=source)
            key, text, _ = material.current_upload(self.case, item)
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(self.url("core:analysis:processing", case_id=self.case.pk))
                panel = page.locator("#case-search-index")
                summary = panel.locator(":scope > summary")
                expect(panel).to_have_attribute("open", "")
                source_total = panel.get_by_text(
                    "1 source in scope for indexing", exact=True
                )
                expect(source_total).to_be_visible()
                expect(panel.get_by_text("Awaiting upload", exact=True)).to_be_visible()
                nudge = panel.get_by_role("button", name="Nudge indexing")
                nudge.focus()
                expect(nudge).to_be_focused()
                nudge.press("Enter")
                expect(
                    page.get_by_text(
                        "Search indexing queued from its last saved position."
                    )
                ).to_be_in_viewport()
                self.db(index.refresh_from_db)
                summary.focus()
                with patch.object(
                    cloudflare,
                    "request",
                    side_effect=[
                        [{"key": key, "id": item.pk.hex, "status": "running"}],
                        text.encode(),
                    ],
                ) as request:
                    self.assertEqual(
                        self.db(
                            lifecycle.sync_index.call, str(index.pk), str(index.token)
                        ),
                        "queued",
                    )
                    # An interrupted upload only reattaches after an exact
                    # key lookup and byte-for-byte content verification.
                    self.assertEqual(
                        request.call_args_list,
                        [
                            call(index, "GET", f"/items?source=builtin&key={key}"),
                            call(index, "GET", f"/items/{item.pk.hex}/download"),
                        ],
                    )
                metric = panel.locator('dt:text-is("Indexing at Cloudflare") + dd')
                expect(metric).to_have_text("1", timeout=15000)
                expect(source_total).to_be_visible()
                expect(summary).to_be_focused()
                expect(panel).to_have_attribute("open", "")
                expect(page.locator("#processing-activity")).to_have_attribute(
                    "data-live-poll", "true"
                )
                summary.press("Enter")
                expect(metric).to_be_hidden()
                page.get_by_role("link", name="View search indexing progress").press(
                    "Enter"
                )
                expect(metric).to_be_visible()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    panel.scroll_into_view_if_needed()
                    self.capture(page, engine, f"search-index-{width}x{height}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                page.evaluate("document.documentElement.style.fontSize = ''")
                panel.scroll_into_view_if_needed()
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "search-index-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "search-index-forced-colors")
                recheck = panel.get_by_role("button", name="Recheck and resync index")
                recheck.focus()
                expect(recheck).to_be_focused()
                recheck.press("Enter")
                expect(panel.get_by_text("Full index recheck queued.")).to_be_visible()
                expect(recheck).to_have_count(0)
                expect(
                    panel.get_by_role("button", name="Nudge indexing")
                ).to_be_visible()
                self.db(index.refresh_from_db)
                self.assertEqual(
                    self.db(lifecycle.sync_index.call, str(index.pk), str(index.token)),
                    "queued",
                )
                expect(
                    panel.get_by_text("Full index recheck in progress.")
                ).to_be_visible(timeout=15000)
            index.delete()

    def test_hidden_tabs_failures_manual_retry_and_revocation(self):
        def unavailable(route):
            # Chromium can abort an empty mock before response.finished() fires.
            route.fulfill(
                status=503, body="Service unavailable", content_type="text/plain"
            )

        activity_url = self.url("cases:activity", case_id=self.case.pk)
        for engine in self.engines:
            run_id = self.queue()
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, self.viewer)
                page.clock.install()
                page.goto(
                    self.url(
                        "core:analysis:detail", case_id=self.case.pk, run_id=run_id
                    )
                )
                expect(page.locator("#processing-activity-count")).to_have_text(
                    "1 queued"
                )
                requests = []
                page.on(
                    "request",
                    lambda request, requests=requests: (
                        requests.append(request)
                        if request.url == activity_url
                        or request.headers.get("x-pandect-live")
                        else None
                    ),
                )
                page.evaluate("""Object.defineProperty(document, 'hidden',
                    {configurable: true, value: true});
                    document.dispatchEvent(new Event('visibilitychange'));""")
                page.clock.run_for(6000)
                self.assertEqual(requests, [])
                self.db(AnalysisRun.objects.filter(pk=run_id).update, status="running")
                page.route(
                    "**/analysis/*/",
                    lambda route: (
                        unavailable(route)
                        if route.request.headers.get("x-pandect-live")
                        else route.continue_()
                    ),
                )
                page.evaluate(
                    "Object.defineProperty(document, 'hidden', "
                    "{configurable: true, value: false}); "
                    "document.dispatchEvent(new Event('visibilitychange'))"
                )
                expect(page.locator("[data-live-message]")).to_contain_text(
                    "Retrying shortly"
                )
                for milliseconds in (11000, 21000):
                    with page.expect_response(
                        lambda response: (
                            response.status == 503
                            and response.request.headers.get("x-pandect-live") == "1"
                        )
                    ) as retry:
                        page.clock.run_for(milliseconds)
                    retry.value.finished()
                expect(page.locator("[data-live-message]")).to_contain_text(
                    "Automatic updates paused"
                )
                for event in ("visibilitychange", "pandect:refresh"):
                    count = len(requests)
                    with page.expect_response(activity_url) as recheck:
                        page.evaluate(
                            "event => document.dispatchEvent(new Event(event))", event
                        )
                    recheck.value.finished()
                    page.clock.run_for(30000)
                    self.assertEqual(len(requests), count + 1)
                expect(page.locator("[data-live-message]")).to_contain_text(
                    "Automatic updates paused"
                )
                page.unroute("**/analysis/*/")
                self.db(AnalysisRun.objects.filter(pk=run_id).update, status="queued")
                self.db(process_run, run_id)
                retry = page.get_by_role("link", name="Retry updates", exact=True)
                retry.focus()
                retry.press("Enter")
                expect(page.locator("#analysis-result")).to_have_attribute(
                    "data-live-poll", "false"
                )
                expect(retry).to_be_focused()
                retry.evaluate("element => element.blur()")
                expect(retry).to_be_hidden()
                # Even when the status endpoint itself failed, returning to this
                # tab must discover revocation without waiting for a manual retry.
                page.route(activity_url, unavailable, times=3)
                for _ in range(3):
                    with page.expect_response(activity_url) as failure:
                        page.evaluate(
                            "document.dispatchEvent(new Event('pandect:refresh'))"
                        )
                    failure.value.finished()
                expect(page.locator("[data-live-message]")).to_contain_text(
                    "Automatic updates paused"
                )
                self.db(
                    CaseMembership.objects.filter(
                        case=self.case, user=self.viewer
                    ).delete
                )
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                expect(page.locator("#analysis-result")).to_have_count(0)
                expect(
                    page.get_by_role("link", name="All cases", exact=True).last
                ).to_be_visible()
                count = len(requests)
                page.clock.run_for(30000)
                self.assertEqual(len(requests), count)
                self.db(
                    CaseMembership.objects.create,
                    case=self.case,
                    user=self.viewer,
                    role="viewer",
                )

    def test_open_reader_keeps_saved_findings_and_history_until_refreshed(self):
        for engine in self.engines:
            prior = self.queue()
            process_run(prior)
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, self.viewer)
                page.goto(
                    self.url(
                        "core:evidence:detail",
                        case_id=self.case.pk,
                        kind="text",
                        evidence_id=self.source.pk,
                    )
                )
                first = page.locator("#evidence-saved-findings li").first
                first.evaluate("el => window.originalFinding = el")
                run = self.db(self.queue)
                self.db(process_run, run)
                page.evaluate("document.dispatchEvent(new Event('pandect:refresh'))")
                button = page.locator("[data-live-refresh-saved]")
                expect(button).to_be_visible()
                added = page.locator(f'#evidence-saved-history a[href*="{run}"]')
                expect(added).to_have_count(0)
                self.assertTrue(first.evaluate("el => el === window.originalFinding"))
                activity = self.url("cases:activity", case_id=self.case.pk)
                page.route(activity, lambda route: route.fulfill(status=503), times=1)
                page.clock.install()
                button.press("Enter")
                expect(page.locator("[data-activity-message]")).to_have_text(
                    "Could not update progress. Retrying shortly."
                )
                expect(added).to_have_count(0)
                page.clock.fast_forward(60_001)
                expect(added).to_have_count(1)
                expect(button).to_be_hidden()
                self.assertFalse(first.evaluate("el => el === window.originalFinding"))

    def test_only_call_import_history_waits_for_explicit_refresh(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic call history",
            file=SimpleUploadedFile("calls.csv", b"Synthetic call CSV", "text/csv"),
        )
        source = CallImportSource.objects.create(
            case=self.case, label="Synthetic line", created_by=self.owner
        )
        batch = CallHistoryImport.objects.create(
            case=self.case,
            document=document,
            source=source,
            source_sha256=document.sha256,
            source_label=source.label,
            uploaded_by=self.owner,
            requested_by=self.owner,
            timezone="UTC",
            parser_version="test.v1",
            status=CallHistoryImport.Status.COMPLETED,
        )
        imports = CallHistoryImport.objects.filter(pk=batch.pk)
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.db(imports.update, status=CallHistoryImport.Status.COMPLETED)
                self.authenticate(page, self.viewer)
                page.goto(
                    self.url("core:analysis:processing", case_id=self.case.pk)
                    + "?call_imports_page=1"
                )
                row = page.locator("#call-import-history").get_by_role(
                    "link", name=document.title
                )
                expect(row).to_contain_text("Complete")
                self.db(imports.update, status=CallHistoryImport.Status.PREPARE_FAILED)
                page.evaluate("document.dispatchEvent(new Event('pandect:refresh'))")
                refresh = page.get_by_role(
                    "link", name="Show updated processing history"
                )
                expect(refresh).to_be_visible()
                expect(row).to_contain_text("Complete")
                refresh.press("Enter")
                expect(row).to_contain_text("Preparation needs attention")

    def test_case_tools_keeps_results_stable_and_detects_short_jobs(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, self.viewer)
                page.clock.install()
                activity_url = self.url("cases:activity", case_id=self.case.pk)
                with page.expect_response(activity_url):
                    page.goto(self.url("core:analysis:index", case_id=self.case.pk))
                title = f"New synthetic source {engine}"
                self.db(
                    TextEvidence.objects.create,
                    case=self.case,
                    uploaded_by=self.owner,
                    title=title,
                    body="Synthetic source material.",
                )
                run_id = self.db(self.queue)
                self.db(process_run, run_id)
                page.clock.fast_forward(30001)
                refresh = page.get_by_role(
                    "link", name="Show updated results", exact=True
                )
                expect(refresh).to_be_visible()
                recent = page.get_by_role("region", name="Latest records")
                expect(recent).not_to_contain_text(title)
                page.evaluate("window.liveSentinel = 42")
                refresh.click()
                expect(recent).to_contain_text(title)
                expect(
                    recent.get_by_role("link", name="live@example.test", exact=True)
                ).to_be_visible()
                expect(refresh).to_be_hidden()
                self.assertEqual(page.evaluate("window.liveSentinel"), 42)

                second_run = self.db(self.queue)
                page.clock.fast_forward(30001)
                badge = page.locator("#processing-activity-count")
                expect(badge).to_have_text("1 queued")
                for width in (1440, 390, 320):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    expect(badge).to_be_visible()
                    self.capture(page, engine, f"case-activity-{width}")
                self.db(process_run, second_run)
                page.clock.fast_forward(5001)
                expect(badge).to_be_hidden()

    def test_evidence_summary_refresh_preserves_archive_and_search_scope(self):
        for engine in self.engines:
            archived_count = TextEvidence.objects.filter(
                case=self.case, is_archived=True
            ).count()
            title = f"Archive-{engine}"
            active = TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=title,
                body="Active dispatch.",
            )
            with (
                self.subTest(engine=engine),
                indexed(self.case, [("original", "text", active.pk)]),
                self.browser_page(engine) as (_, page),
            ):
                self.sign_in(page, self.viewer)
                page.clock.install()
                url = self.url("core:evidence:list", case_id=self.case.pk)
                url += f"?state=archived&q={title}"
                with page.expect_response(
                    self.url("cases:activity", case_id=self.case.pk)
                ):
                    page.goto(url)
                page.locator(".evidence-breakdown > summary").press("Enter")
                summary = page.get_by_role("region", name="Archived evidence by type")
                expect(summary).to_be_visible()
                text_count = (
                    summary.locator(".case-summary-card")
                    .filter(has=page.get_by_text("Text", exact=True))
                    .locator("dd")
                )
                records = page.locator("#evidence-records")
                expect(text_count).to_have_text(str(archived_count))
                expect(
                    records.get_by_text(
                        "Keyword search covers active evidence only.", exact=False
                    )
                ).to_be_visible()
                self.db(
                    TextEvidence.objects.create,
                    case=self.case,
                    uploaded_by=self.owner,
                    title=title,
                    body="Synthetic archived evidence.",
                    is_archived=True,
                    archive_changed_by=self.owner,
                    archive_changed_at=datetime.now(UTC),
                )
                page.clock.fast_forward(30001)
                refresh = page.get_by_role(
                    "link", name="Show updated results", exact=True
                )
                expect(refresh).to_be_visible()
                expect(text_count).to_have_text(str(archived_count))
                page.evaluate("window.liveSentinel = 42")
                refresh.click()
                # Archived originals remain readable through the collection.
                # Hosted search includes active sources only.
                expect(
                    records.get_by_text(
                        "Keyword search covers active evidence only.", exact=False
                    )
                ).to_be_visible()
                expect(refresh).to_be_hidden()
                expect(text_count).to_have_text(str(archived_count + 1))
                expect(summary).to_be_visible()
                expect(page).to_have_url(url)
                self.assertEqual(page.evaluate("window.liveSentinel"), 42)
                page.get_by_role("searchbox", name="Filter evidence").fill("")
                page.clock.fast_forward(1000)
                expect(records.get_by_role("link", name=title)).to_be_visible()
                expect(page).to_have_url(url.split("&q=")[0])

    def test_idle_processing_and_open_evidence_discover_finished_work(self):
        for engine in self.engines:
            for route in ("core:analysis:processing", "core:evidence:detail"):
                with (
                    self.subTest(engine=engine, route=route),
                    self.browser_page(engine) as (_, page),
                ):
                    self.sign_in(page, self.viewer)
                    kwargs = {"case_id": self.case.pk}
                    if route == "core:evidence:detail":
                        kwargs.update(kind="text", evidence_id=self.source.pk)
                    activity_url = self.url("cases:activity", case_id=self.case.pk)
                    fragments = []
                    page.on(
                        "request",
                        lambda req, fragments=fragments: (
                            fragments.append(req.url)
                            if req.headers.get("x-pandect-live") == "1"
                            else None
                        ),
                    )
                    page.clock.install()
                    with page.expect_response(activity_url):
                        page.goto(
                            self.url(route, **kwargs)
                            + (
                                "?history=1"
                                if route == "core:analysis:processing"
                                else ""
                            )
                        )
                    page.evaluate("window.liveSentinel = 42")
                    history = page.locator(
                        "#processing-check-history .analysis-history-row"
                    )
                    prior_history = history.count()
                    if prior_history:
                        history.first.evaluate("el => window.savedHistoryRow = el")
                    with page.expect_response(activity_url):
                        page.clock.fast_forward(30001)
                    self.assertEqual(fragments, [])
                    run_id = self.db(self.queue)
                    self.db(process_run, run_id)
                    with page.expect_response(
                        lambda res: res.request.headers.get("x-pandect-live") == "1"
                    ):
                        page.clock.fast_forward(30001)
                    if route == "core:analysis:processing":
                        row = page.locator(f'#processing-results a[href*="{run_id}"]')
                        if prior_history:
                            refresh = page.locator("[data-live-refresh-saved]")
                            expect(refresh).to_be_visible()
                            expect(row).to_have_count(0)
                            self.assertTrue(
                                history.first.evaluate(
                                    "el => el === window.savedHistoryRow"
                                )
                            )
                            refresh.click()
                        expect(row).to_have_count(1)
                    else:
                        expect(page.locator("#evidence-findings")).to_contain_text(
                            "live@example.test"
                        )
                    self.assertEqual(page.evaluate("window.liveSentinel"), 42)
                    self.assertTrue(fragments)

    def test_import_previews_become_review_forms_in_place(self):
        def vehicle_preview():
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Synthetic locations",
                file=SimpleUploadedFile("locations.csv", csv_content(), "text/csv"),
            )
            batch = VehicleLocationImport.objects.create(
                case=self.case,
                document=document,
                uploaded_by=self.owner,
                timezone="UTC",
            )
            enqueue_preparation(self.owner, self.case.pk, batch.pk)
            batch.refresh_from_db()
            return batch

        def message_preview():
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Synthetic messages",
                file=SimpleUploadedFile("messages.csv", message_csv(), "text/csv"),
            )
            run, _ = start_run(
                self.owner,
                self.case.pk,
                "imessage_import",
                [{"kind": "document", "id": str(document.pk)}],
                parameters={"phase": "preview", "timezone": "UTC"},
            )
            return run

        for engine in self.engines:
            for kind in ("vehicle", "message"):
                record = vehicle_preview() if kind == "vehicle" else message_preview()
                with (
                    self.subTest(engine=engine, kind=kind),
                    self.browser_page(engine) as (_, page),
                ):
                    self.sign_in(page)
                    if kind == "vehicle":
                        url = self.url(
                            "geo:vehicle_import_review",
                            case_id=self.case.pk,
                            import_id=record.pk,
                        )
                    else:
                        url = self.url(
                            "phone:imessage_review",
                            case_id=self.case.pk,
                            run_id=record.pk,
                        )
                    page.goto(url)
                    page.evaluate("window.liveSentinel = 42")
                    if kind == "vehicle":
                        self.db(process_import, str(record.pk), str(record.job_token))
                        expect(
                            page.get_by_role(
                                "heading", name="Choose the vehicles", exact=True
                            )
                        ).to_be_visible(timeout=15000)
                    else:
                        self.db(process_run, record.pk)
                        expect(
                            page.get_by_role(
                                "link", name="Review prepared messages", exact=True
                            )
                        ).to_be_visible(timeout=15000)
                    expect(page.locator("[data-live-region]")).to_have_attribute(
                        "data-live-poll", "false"
                    )
                    self.assertEqual(page.evaluate("window.liveSentinel"), 42)
                    if kind == "message":
                        page.get_by_role(
                            "link", name="Review prepared messages", exact=True
                        ).click()
                        expect(
                            page.get_by_role(
                                "button", name="Import messages", exact=True
                            )
                        ).to_be_visible()

    def test_typing_filters_the_collection_and_preserves_the_open_reader(self):
        self.enterContext(indexed(self.case, [("original", "text", self.source.pk)]))
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(self.url("cases:case_list"))
                cases = page.locator("[data-collection-kind=cases]")
                search = page.get_by_role("searchbox", name="Search cases")
                with page.expect_response(
                    lambda response: (
                        response.request.headers.get("x-pandect-live") == "collection"
                    )
                ) as result:
                    search.fill("No such synthetic case")
                self.assertEqual(result.value.status, 200)
                expect(
                    cases.get_by_role("heading", name="No matching cases")
                ).to_be_visible()
                expect(search).to_be_focused()
                search.fill("Synthetic live")
                expect(
                    cases.get_by_role("link", name="Synthetic live case")
                ).to_be_visible()
                expect(page.get_by_role("link", name="Clear filters")).to_be_visible()
                filtered_url = page.url
                cases.get_by_role("link", name="Synthetic live case").click()
                page.go_back()
                expect(search).to_have_value("Synthetic live")
                self.assertEqual(page.url, filtered_url)

                detail_url = self.url(
                    "core:evidence:detail",
                    case_id=self.case.pk,
                    kind="text",
                    evidence_id=self.source.pk,
                )
                start = datetime(2026, 1, 1, tzinfo=UTC)
                page.clock.install(time=start)
                page.clock.pause_at(start + timedelta(minutes=1))
                page.goto(detail_url + "?type=text&state=all&page=2")
                query = page.get_by_role("searchbox", name="Filter evidence")
                records = page.locator("#evidence-records")
                page.evaluate("""() => {
                    window.originalNode = document.querySelector('.evidence-original');
                    window.initialHistoryLength = history.length;
                    window.collectionQueries = [];
                    const fetch = window.fetch;
                    window.fetch = async (url, options) => {
                        if (options?.headers?.["X-Pandect-Live"] !== "collection") {
                            return fetch(url, options);
                        }
                        const q = new URL(url, location.href).searchParams.get("q");
                        window.collectionQueries.push(q);
                        const response = await fetch(url, options);
                        if (q === 'delayed') {
                            document.body.dataset.delayed = "true";
                            await new Promise(r => { window.releaseResults = r; });
                        }
                        return response;
                    };
                }""")
                query.fill("delayed")
                page.clock.run_for(301)
                expect(page.locator("body")).to_have_attribute("data-delayed", "true")
                page.clock.run_for(301)
                expect(page.get_by_text("Searching…", exact=True)).to_be_visible()
                query.fill("intermediate")
                query.fill("proposed meeting")
                # Hold the first request across a full debounce period.
                page.clock.run_for(400)
                self.assertEqual(page.evaluate("window.collectionQueries"), ["delayed"])
                page.evaluate("window.releaseResults()")
                expect(
                    records.get_by_role(
                        "link", name="Synthetic live source", exact=False
                    ).first
                ).to_be_visible()
                expect(page).to_have_url(
                    detail_url + "?type=text&state=all&q=proposed+meeting"
                )
                self.assertEqual(
                    page.evaluate("window.collectionQueries"),
                    ["delayed", "proposed meeting"],
                )
                expect(query).to_be_focused()
                self.assertIn("type=text&state=all", page.url)
                self.assertNotIn("page=2", page.url)
                self.assertTrue(
                    page.evaluate("history.length === window.initialHistoryLength")
                )
                self.assertTrue(
                    page.evaluate(
                        "document.querySelector('.evidence-original')"
                        " === window.originalNode"
                    )
                )
                expect(records.locator('[aria-current="true"]')).to_have_count(1)
                query.fill("missing record")
                page.clock.run_for(301)
                expect(
                    records.get_by_role("heading", name="No matching evidence")
                ).to_be_visible()
                expect(page.locator("#evidence-reader h1")).to_have_text(
                    "Synthetic live source"
                )
                filters = page.locator(".evidence-filters[open] > summary")
                if filters.is_visible():
                    filters.click()
                self.assertGreaterEqual(query.bounding_box()["width"], 100)
                for width, height in ((1440, 900), (390, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    self.capture(page, engine, f"filtered-reader-{width}")

    def test_collection_access_loss_offers_recovery_without_case_activity(self):
        cases_url = self.url("cases:case_list")
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.clock.install()
                expect(page.locator("[data-case-activity-url]")).to_have_count(0)
                requests = []

                def expired_search(route, *, requests=requests):
                    if route.request.headers.get("x-pandect-live") == "collection":
                        requests.append(route.request.url)
                        route.fulfill(status=401)
                    else:
                        route.continue_()

                page.route(f"{cases_url}**", expired_search)
                search = page.get_by_role("searchbox", name="Search cases")
                search.fill("Synthetic case")
                page.clock.run_for(300)
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                recovery = page.locator("main").get_by_role(
                    "link", name="All cases", exact=True
                )
                expect(recovery).to_be_visible()
                expect(search).to_have_count(0)
                self.capture(page, engine, "collection-access-recovery")
                page.clock.run_for(1000)
                self.assertEqual(len(requests), 1)
                recovery.click()
                expect(page).to_have_url(cases_url)
                expect(search).to_have_value("")

    def test_case_collection_access_loss_stops_in_flight_activity(self):
        self.enterContext(indexed(self.case, [("original", "text", self.source.pk)]))
        activity_url = self.url("cases:activity", case_id=self.case.pk)
        evidence_url = self.url("core:evidence:list", case_id=self.case.pk)
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, self.viewer)
                page.clock.install()
                with page.expect_response(activity_url) as initial:
                    page.goto(evidence_url)
                initial.value.finished()
                page.evaluate(
                    """(activityUrl) => {
                        const fetch = window.fetch;
                        window.activityRequests = 0;
                        window.fetch = async (url, options) => {
                            if (new URL(url, location.href).href !== activityUrl) {
                                return fetch(url, options);
                            }
                            window.activityRequests++;
                            const response = await fetch(url, options);
                            const read = response.json.bind(response);
                            response.json = async () => {
                                const snapshot = await read();
                                await new Promise(resolve => {
                                    window.releaseActivity = resolve;
                                    document.body.dataset.activityDelayed = "true";
                                });
                                return snapshot;
                            };
                            return response;
                        };
                    }""",
                    activity_url,
                )
                page.clock.run_for(31000)
                expect(page.locator("body")).to_have_attribute(
                    "data-activity-delayed", "true"
                )

                page.route(
                    f"{evidence_url}**",
                    lambda route: (
                        route.fulfill(status=404)
                        if route.request.headers.get("x-pandect-live") == "collection"
                        else route.continue_()
                    ),
                )
                search = page.get_by_role("searchbox", name="Filter evidence")
                search.fill("Synthetic query")
                page.clock.run_for(300)
                recovery = page.locator("main").get_by_role(
                    "link", name="All cases", exact=True
                )
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                expect(recovery).to_have_count(1)
                expect(recovery).to_be_visible()
                expect(search).to_have_count(0)
                expect(page.get_by_text("Synthetic live source")).to_have_count(0)

                page.evaluate("window.releaseActivity()")
                page.clock.run_for(61000)
                expect(recovery).to_have_count(1)
                expect(recovery).to_be_visible()
                self.assertEqual(page.evaluate("window.activityRequests"), 1)
                self.capture(page, engine, "case-collection-access-recovery")

    def test_offline_browsing_keeps_structural_and_local_keyword_controls(self):
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, self.viewer)
                page.goto(
                    self.url("core:evidence:list", case_id=self.case.pk)
                    + "?q=meeting&type=text"
                )
                expect(
                    page.locator("#case-search-query, #evidence-query")
                ).to_have_count(2)
                results = page.locator("#evidence-records")
                expect(
                    results.locator(".evidence-row").filter(has_text=self.source.title)
                ).to_be_visible()
                results.get_by_role(
                    "link", name="Clear keywords and keep filters"
                ).click()
                expect(page).to_have_url(
                    self.url("core:evidence:list", case_id=self.case.pk) + "?type=text"
                )
                expect(page.locator("#evidence-type")).to_have_value("text")

    def test_mobile_typing_in_people_vehicles_findings_and_images(self):
        person = Person.objects.create(case=self.case, first_name="Collection fixture")
        vehicle = Vehicle.objects.create(case=self.case, model="Collection fixture")
        self.enterContext(
            indexed(
                self.case,
                [("record", "person", person.pk), ("record", "vehicle", vehicle.pk)],
            )
        )
        case_args = {"case_id": self.case.pk}
        screens = (
            (self.url("people:list", **case_args), "people", "Search people"),
            (self.url("vehicle:list", **case_args), "vehicles", "Search vehicles"),
            (
                self.url("core:analysis:browse", **case_args),
                "findings",
                "Search findings",
            ),
            (
                self.url("core:evidence:list", **case_args)
                + "?type=image&view=gallery",
                "images",
                "Search images",
            ),
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.set_viewport_size({"width": 390, "height": 844})
                for url, kind, label in screens:
                    with self.subTest(collection=kind):
                        page.goto(url)
                        query = page.locator("[data-collection-form]").get_by_label(
                            label
                        )
                        query.fill("unmatched")
                        collection = page.locator(f'[data-collection-kind="{kind}"]')
                        expect(collection).to_have_attribute(
                            "data-collection-count", "0"
                        )
                        expect(page).to_have_url(
                            url + ("&" if "?" in url else "?") + "q=unmatched"
                        )
                        expect(query).to_be_focused()
                        if kind == "people":
                            self.capture(page, engine, "mobile-filtered-people")
                        query.fill("")
                        expect(page).to_have_url(url)


@override_settings(PANDECT_AIRGAP=True)
class LiveGraphBrowserTests(BrowserTestCase):
    artifact_subdirectory = "live-graph"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("graph-owner")
        self.viewer = self.make_user("graph-viewer")

    def prepare(self, page, owner):
        case = self.db(Case.objects.create, owner=self.owner, name="Two private tabs")
        self.db(
            CaseMembership.objects.create, case=case, user=self.viewer, role="viewer"
        )
        self.authenticate(page, self.viewer)
        self.authenticate(owner, self.owner)
        return case

    def note(self, case, title):
        return self.db(
            TextEvidence.objects.create,
            case=case,
            uploaded_by=self.owner,
            title=title,
            body="Original wording.",
        )

    @contextmanager
    def hold_update(self, page, url):
        pending = []
        page.route(url + "**", lambda route: pending.append(route), times=1)
        with page.expect_request(
            lambda req: req.headers.get("x-pandect-live") == "graph"
        ):
            page.evaluate("document.dispatchEvent(new Event('pandect:refresh'))")
        yield
        (route,) = pending
        route.continue_()

    def pause_graph(self, page, url):
        page.route(url + "**", lambda route: route.fulfill(status=503), times=3)
        for _ in range(3):
            with page.expect_response(
                lambda response: response.status == 503
            ) as failed:
                page.evaluate("document.dispatchEvent(new Event('pandect:refresh'))")
            failed.value.finished()
        expect(page.locator("[data-activity-message]")).to_contain_text(
            "Automatic updates paused"
        )

    def test_reader_reconnect_late_result_archive_supersession_and_revocation(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, use_event_source=True) as (_, page),
                self.browser_page(engine) as (_, owner),
            ):
                case = self.prepare(page, owner)
                first = self.note(case, "Private first account")
                url = self.url("core:analysis:graph", case_id=case.pk)
                page.add_init_script("""window.EventSource = class extends EventTarget {
                    static OPEN=1;
                    static CLOSED=2;
                    constructor(url) {
                        super();
                        this.url=new URL(url,location.href).href;
                        window.graphStream=this;
                        queueMicrotask(()=>this.resume());
                    }
                    resume(){this.readyState=1;this.onopen?.();}
                    close(){this.readyState=2;}
                };""")
                page.goto(url)
                owner.goto(
                    self.url(
                        "core:evidence:detail",
                        case_id=case.pk,
                        kind="text",
                        evidence_id=first.pk,
                    )
                )
                graph = page.locator(".graph-workspace")
                update = page.get_by_role("link", name="Show updated results")
                notify = "window.graphStream.dispatchEvent(new Event('change'))"
                self.db(publish_graph_result, case, first)
                page.evaluate(notify)
                expect(graph).to_contain_text(first.title)
                self.db(publish_graph_result, case, first, additional=True)
                page.evaluate(notify)
                expect(graph).to_contain_text("2 citations on this page")
                expect(update).to_be_hidden()
                graph.locator(".graph-group a").first.press("Enter")
                expect(page.locator("#citation")).to_be_focused()
                graph.locator("details summary").press("Enter")
                page.evaluate(
                    "window.graphStream.readyState=0;window.graphStream.onerror()"
                )
                later = self.note(case, "Second account")
                self.db(publish_graph_result, case, later, count=6)
                page.evaluate("window.graphStream.resume()")
                expect(update).to_be_visible()
                expect(graph).not_to_contain_text(later.title)
                self.capture(page, engine, "change-pending")
                update.press("Enter")
                expect(update).to_be_hidden()
                expect(page.locator("#citation")).to_have_text(first.title)
                expect(page.locator(".graph-reader details[open]")).to_have_count(1)
                self.assertIn("page=2", page.url)
                page.reload()
                expect(page.locator("#citation")).to_have_text(first.title)
                held = []

                def delay(route, _request, held=held):
                    held.append((route, route.fetch()))

                page.route(url + "**", delay, times=1)
                self.note(case, "A change in another branch")
                with page.expect_request(
                    lambda req: req.headers.get("x-pandect-live") == "graph"
                ):
                    page.evaluate(notify)
                self.open_evidence_panel(owner, "more")
                owner.get_by_role("button", name="Archive", exact=True).click()
                expect(
                    owner.get_by_role("status").filter(has_text="Evidence archived.")
                ).to_be_visible()
                page.evaluate(notify)
                expect(page.locator("#citation")).to_have_count(0)
                expect(
                    page.get_by_role("link", name="Finding citations", exact=True)
                ).to_be_focused()
                expect(
                    page.get_by_text(
                        "This selection is no longer available.", exact=False
                    )
                ).to_be_visible()
                ((route, response),) = held
                route.fulfill(response=response)
                expect(graph).not_to_contain_text(first.title)
                self.assertNotIn("finding=", page.url)
                graph.locator(".graph-group a").first.press("Enter")
                expect(page.locator("#citation")).to_have_text(later.title)
                self.db(publish_graph_result, case, later, count=0)
                with self.hold_update(page, url):
                    graph.get_by_role("link", name="Back to graph", exact=True).press(
                        "Enter"
                    )
                    self.assertIn("#citation-", page.url)
                expect(graph).to_contain_text("No current findings")
                expect(
                    page.get_by_role("link", name="Finding citations", exact=True)
                ).to_be_focused()
                expect(graph).not_to_contain_text(later.title)
                self.assertNotIn("#citation-", page.url)
                self.capture(page, engine, "withdrawn")
                self.note(case, "Change during a service interruption")
                self.pause_graph(page, url)
                self.assertEqual(page.evaluate("window.graphStream.readyState"), 1)
                member = self.db(
                    CaseMembership.objects.get, case=case, user=self.viewer
                )
                owner.goto(
                    self.url(
                        "cases:membership_remove",
                        case_id=case.pk,
                        membership_id=member.pk,
                    )
                )
                owner.get_by_role(
                    "checkbox", name="I understand and want to continue."
                ).check()
                owner.get_by_role("button", name="Remove collaborator").click()
                expect(
                    owner.get_by_role("heading", name="Case settings")
                ).to_be_visible()
                page.evaluate(
                    "window.graphStream.dispatchEvent(new Event('access-lost'))"
                )
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                expect(page.locator("body")).not_to_contain_text(case.name)
                expect(graph).to_have_count(0)

    def test_replacing_a_focused_citation_waits_for_confirmation(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                case = self.db(
                    Case.objects.create, owner=self.owner, name="Revised analysis"
                )
                self.authenticate(page, self.owner)
                note = self.note(case, "One original")
                self.db(publish_graph_result, case, note)
                page.goto(
                    self.url("core:analysis:graph", case_id=case.pk),
                    wait_until="networkidle",
                )
                graph = page.locator(".graph-workspace")
                update = page.get_by_role("link", name="Show updated results")
                link_id = graph.locator(".graph-group a").get_attribute("id")
                citation = graph.locator(f"#{link_id}")
                citation.press("Enter")
                expect(graph.locator("#citation")).to_be_focused()
                graph.get_by_role("link", name="Close citation").press("Enter")
                expect(citation).to_be_focused()
                self.assertIn(f"#{link_id}", page.url)
                refresh = "document.dispatchEvent(new Event('pandect:refresh'))"
                self.db(publish_graph_result, case, note, additional=True)
                page.evaluate(refresh)
                expect(graph).to_contain_text("2 citations on this page")
                expect(citation).to_be_focused()
                self.assertIn(f"#{link_id}", page.url)
                expect(update).to_be_hidden()

                self.db(publish_graph_result, case, note, count=2)
                page.evaluate(refresh)
                expect(update).to_be_visible()
                expect(citation).to_be_focused()
                expect(graph).to_contain_text("2 citations on this page")
                update.press("Enter")
                expect(graph).to_contain_text("3 citations on this page")
                expect(citation).to_have_count(0)
                self.assertNotIn(f"#{link_id}", page.url)
                expect(update).to_be_hidden()
                expect(
                    graph.get_by_role("heading", name="Originals and findings")
                ).to_be_focused()

    def test_late_reset_keeps_the_new_comparison_choice(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                case = self.db(
                    Case.objects.create, owner=self.owner, name="Changed choice"
                )
                self.authenticate(page, self.owner)
                first = self.note(case, "Withdrawn choice")
                second = self.note(case, "Available choice")
                self.db(publish_graph_result, case, first)
                self.db(publish_graph_result, case, second)
                url = self.url("core:analysis:graph", case_id=case.pk)
                page.goto(url + "?view=shared", wait_until="networkidle")
                old = page.get_by_role("checkbox", name="Withdrawn choice")
                current = page.get_by_role("checkbox", name="Available choice")
                old.check()
                self.db(publish_graph_result, case, first, count=0)
                with self.hold_update(page, url):
                    old.uncheck()
                    current.check()
                update = page.get_by_role("link", name="Show updated results")
                expect(update).to_be_visible()
                expect(current).to_be_checked()
                update.press("Enter")
                expect(update).to_be_hidden()
                expect(old).to_have_count(0)
                expect(current).to_be_checked()

    def test_reordering_keeps_checked_findings_and_focused_original(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                case = self.db(
                    Case.objects.create, owner=self.owner, name="Moved records"
                )
                self.authenticate(page, self.owner)
                first = self.note(case, "My first choice")
                self.db(publish_graph_result, case, first)
                url = self.url("core:analysis:graph", case_id=case.pk)
                page.goto(url + "?view=shared", wait_until="networkidle")
                graph = page.locator(".graph-workspace")
                update = page.get_by_role("link", name="Show updated results")
                choice = graph.get_by_role(
                    "checkbox", name="My first choice", exact=False
                )
                choice.check()
                self.db(
                    publish_graph_result,
                    case,
                    self.note(case, "Newer"),
                    count=FINDINGS_PER_PAGE,
                )
                page.evaluate("document.dispatchEvent(new Event('pandect:refresh'))")
                expect(update).to_be_visible()
                expect(choice).to_be_checked()
                update.press("Enter")
                expect(graph).to_contain_text("1 selected on other pages")
                expect(
                    graph.locator('input[type="hidden"][name="chosen"]')
                ).to_have_count(1)
                graph.get_by_role("button", name="Next").press("Enter")
                expect(choice).to_be_checked()

                person = self.db(Person.objects.create, case=case, first_name="River")
                places = [
                    PointOfInterest(
                        person=person, created_by=self.owner, latitude=1, longitude=2
                    )
                    for _ in range(PAGE_SIZE + 2)
                ]
                places.sort(key=lambda row: row.pk)
                selected = places.pop()
                self.db(selected.save)
                page.goto(
                    url + "?view=groups&section=places&group=poi",
                    wait_until="networkidle",
                )
                link = graph.locator(f"#record-{selected.pk}")
                link.focus()
                self.db(PointOfInterest.objects.bulk_create, places)
                page.evaluate("document.dispatchEvent(new Event('pandect:refresh'))")
                expect(update).to_be_visible()
                expect(link).to_be_focused()
                update.press("Enter")
                expect(update).to_be_hidden()
                expect(link).to_be_focused()
                self.assertIn("page=2", page.url)
                self.assertIn("group=poi", page.url)
                page.get_by_role("link", name="Group list", exact=True).press("Enter")
                page.wait_for_load_state("networkidle")
                expect(link).to_be_visible()
                self.assertIn("page=2", page.url)
                link.focus()

                # A failed read retains the selection. The explicit update link
                # must still work after automatic retries have paused.
                self.db(
                    PointOfInterest.objects.filter(pk=selected.pk).update, kind="work"
                )
                self.pause_graph(page, url)
                expect(link).to_be_focused()
                update.press("Enter")
                expect(link).to_contain_text("Work · River")
                expect(link).to_be_focused()
                expect(update).to_be_hidden()

    def test_polling_preserves_place_and_association_offline(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, reduced_motion="reduce") as (_, page),
                self.browser_page(engine) as (_, owner),
            ):
                case = self.prepare(page, owner)
                page.emulate_media(color_scheme="dark")
                people = [
                    self.db(Person.objects.create, case=case, first_name=name)
                    for name in ("River", "Brook")
                ]
                page.set_viewport_size({"width": 390, "height": 844})
                url = self.url("core:analysis:graph", case_id=case.pk)
                page.clock.install()
                page.goto(url + "?view=list&section=places", wait_until="networkidle")
                graph = page.locator(".graph-workspace")
                owner.goto(
                    self.url("geo:poi_create", case_id=case.pk)
                    + "?person="
                    + str(people[0].pk)
                )
                owner.get_by_label("POI type", exact=True).select_option("work")
                owner.get_by_label("Latitude", exact=True).fill("43.65")
                owner.get_by_label("Longitude", exact=True).fill("-79.39")
                owner.get_by_role("button", name="Add POI", exact=True).click()
                expect(
                    owner.get_by_role("heading", name="Work · River")
                ).to_be_visible()
                page.clock.fast_forward(31000)
                graph.get_by_role("link").filter(
                    has_text="Person points of interest"
                ).press("Enter")
                page.wait_for_load_state("networkidle")
                place = graph.locator('[id^="record-"]')
                expect(place).to_contain_text("Work · River")
                page.evaluate("document.documentElement.style.fontSize = '125%'")
                place.focus()
                place.scroll_into_view_if_needed()
                for field, value, expected in (
                    ("POI type", "home", "Home · River"),
                    ("Person", str(people[1].pk), "Home · Brook"),
                ):
                    owner.get_by_role("link", name="Edit POI").click()
                    owner.get_by_label(field, exact=True).select_option(value)
                    owner.get_by_role("button", name="Save changes").click()
                    expect(owner.get_by_role("heading", name=expected)).to_be_visible()
                    page.clock.fast_forward(31000)
                    expect(place).to_contain_text(expected)
                    expect(place).to_be_focused()
                    self.assertIn("group=poi", page.url)
                    expect(place).to_be_in_viewport()
                    self.assertEqual(
                        page.evaluate("document.documentElement.style.fontSize"), "125%"
                    )
                self.capture(page, engine, "reassigned")
                owner.locator("summary").filter(has_text="Record details").press(
                    "Enter"
                )
                owner.get_by_role("link", name="Delete POI").click()
                owner.get_by_role(
                    "checkbox", name="I understand this permanently deletes this POI."
                ).check()
                owner.get_by_role("button", name="Permanently delete POI").click()
                expect(
                    owner.get_by_role("heading", name="Brook", exact=True)
                ).to_be_visible()
                page.clock.fast_forward(31000)
                expect(place).to_have_count(0)
                expect(
                    page.get_by_role("link", name="Group list", exact=True)
                ).to_be_focused()
                expect(graph).not_to_contain_text("Brook")
                self.assertNotIn("group=poi", page.url)

                self.note(case, "Only access checks should continue")
                self.pause_graph(page, url)
                self.db(
                    CaseMembership.objects.filter(case=case, user=self.viewer).delete
                )
                page.clock.fast_forward(31000)
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                expect(graph).to_have_count(0)
