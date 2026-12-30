"""Synthetic saved-trip map journeys with mocked tile and geocoder responses."""

import io
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import connections
from django.test import override_settings
from django.urls import reverse
from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

from cases.models import Case
from config.tests.browser_artifacts import (
    artifact_directory,
    capture_failure_png,
    capture_png,
)
from config.tests.browser_base import BrowserLiveServerTestCase
from core.analysis.address_estimates import set_address_estimate
from core.analysis.navigation import finding_url
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.case_search.tests.fixtures import indexed
from geo.address_assessments import METHOD_VERSION as ADDRESS_METHOD_VERSION
from geo.analysis.external.geocoding import Geocoder
from geo.assessment_models import TripAddressAssessment, TripAddressAssessmentSource
from geo.models import LocationEvidence, PointOfInterest, VehicleLocationEvidence
from geo.tests.testing import LOCAL_GEOCODER
from geo.trip_jobs import process_trips
from geo.trip_processing import prepare_case_trips, saved_trips
from people.models import Person
from vehicle.models import Vehicle


@override_settings(
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    PANDECT_MAP_TILE_URL="https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    PANDECT_MAP_TILE_ORIGIN="https://tile.openstreetmap.org",
)
class InvestigationMapBrowserTests(BrowserLiveServerTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(
            username="map-investigator", email="map@example.test"
        )
        EmailAddress.objects.create(
            user=self.owner, email=self.owner.email, verified=True, primary=True
        )
        self.case = Case.objects.create(
            owner=self.owner, name="Synthetic harbour investigation"
        )
        self.person = Person.objects.create(case=self.case, first_name="Alex Example")
        self.vehicle = Vehicle.objects.create(case=self.case, make="Synthetic van")
        records = []
        for index in range(505):
            item = VehicleLocationEvidence(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=self.vehicle,
                title=f"Synthetic trip source {index}",
                address=f"{index} Example Street",
                latitude="43.64",
                longitude=Decimal("-79.38") + Decimal(index) / 100000,
                observed_at=datetime(2026, 11, 1, 12, tzinfo=UTC)
                + timedelta(seconds=index),
                speed_kmh=(0, 45, 75, None)[index // 127],
            )
            item._prepare_original()
            records.append(item)
        VehicleLocationEvidence.objects.bulk_create(records)
        LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Raw location excluded from trip map",
            latitude=1,
            longitude=1,
        )
        self.build_trips()
        self.trip = saved_trips(self.case).get()
        self.client.force_login(self.owner)
        self.cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        self.map_url = self.live_server_url + reverse(
            "geo:case_map", args=(self.case.pk,)
        )
        self.detail_url = self.live_server_url + reverse(
            "geo:trip_detail", args=(self.case.pk, self.trip.pk)
        )
        self.artifacts = artifact_directory("maps")
        buffer = io.BytesIO()
        image = Image.new("RGB", (256, 256), "#edf0e4")
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 150, 256, 256), fill="#d4e5ec")
        draw.line((0, 80, 256, 180), fill="white", width=9)
        image.save(buffer, "PNG")
        self.tile = buffer.getvalue()

    def build_trips(self, *, vehicle_ids=None):
        generation = prepare_case_trips(
            self.owner, self.case.pk, vehicle_ids=vehicle_ids
        )[0]
        for _ in range(10):
            if generation.status == "complete":
                return
            process_trips(str(generation.pk), str(generation.token))
            generation.refresh_from_db()
        self.fail(f"Synthetic trip processing did not complete: {generation.status}")

    def engines(self):
        return os.environ.get("PANDECT_BROWSER_ENGINES", "chromium,webkit").split(",")

    def authenticate(self, context):
        self.use_activity_polling(context)
        context.add_cookies(
            [
                {
                    "name": settings.SESSION_COOKIE_NAME,
                    "value": self.cookie,
                    "url": self.live_server_url,
                }
            ]
        )

    @contextmanager
    def map_browser(self, playwright, engine):
        browser = getattr(playwright, engine).launch()
        try:
            yield browser
        except Exception:
            for number, page in enumerate(
                (page for context in browser.contexts for page in context.pages), 1
            ):
                failure = self.artifacts / (
                    f"{engine}-failure-{self._testMethodName}-page-{number}.png"
                )
                capture_failure_png(page, failure)
            raise
        finally:
            browser.close()

    def capture(self, page, engine, name, *, wait_for_trip=True):
        page.evaluate("window.scrollTo(0, 0)")
        if wait_for_trip and page.locator(".trip-path-canvas").count():
            page.evaluate(
                "() => new Promise(resolve => requestAnimationFrame("
                "() => requestAnimationFrame(resolve)))"
            )
            expect(page.locator("[data-case-map]")).to_have_attribute(
                "data-trip-complete", "true"
            )
        capture_png(
            page,
            path=str(self.artifacts / f"{engine}-{name}.png"),
            full_page=True,
            caret="initial",
        )

    def in_database(self, operation):
        def run():
            try:
                return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(run).result()

    def mock_tiles(self, context, requests):
        def serve(route):
            if "/map/tiles/" in route.request.url:
                requests.append(route.request)
                route.fulfill(status=200, content_type="image/png", body=self.tile)
            elif route.request.url.startswith(self.live_server_url + "/"):
                route.continue_()
            else:
                route.abort()

        context.route("**/*", serve)

    def test_day_map_keeps_viewport_and_distinguishes_trips(self):
        vehicle = Vehicle.objects.create(case=self.case, make="Harbour shuttle")
        stops = (
            "Ferry terminal",
            "East pier",
            "Repair yard",
            "Dock office",
            "West gate",
        )
        start = datetime(2026, 11, 1, 14, tzinfo=UTC)
        records = []
        # Tomorrow's two trips have identical geometry, far from today's routes.
        for index, stop in enumerate((*stops, "Northern depot", "Northern depot")):
            if index < len(stops):
                departure = start + timedelta(minutes=90 * index)
                latitude = Decimal("43.64") + index * Decimal(".003")
                longitude = Decimal("-79.38") + index * Decimal(".002")
            else:
                departure = start + timedelta(days=1, minutes=90 * (index - len(stops)))
                latitude, longitude = Decimal("45.52"), Decimal("-75.69")
            for point, offset in enumerate((0, 2, 1)):
                record = VehicleLocationEvidence(
                    case=self.case,
                    vehicle=vehicle,
                    uploaded_by=self.owner,
                    title=f"{stop} observation {point + 1}",
                    address=f"{point + 1} {stop}",
                    latitude=latitude + point * Decimal(".001"),
                    longitude=longitude + offset * Decimal(".002"),
                    observed_at=departure + timedelta(minutes=point),
                    speed_kmh=25,
                )
                record._prepare_original()
                records.append(record)
        VehicleLocationEvidence.objects.bulk_create(records)
        self.build_trips(vehicle_ids=[vehicle.pk])

        with sync_playwright() as playwright:
            for engine in self.engines():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    context = browser.new_context(
                        viewport={"width": 1440, "height": 900}, reduced_motion="reduce"
                    )
                    self.authenticate(context)
                    self.mock_tiles(context, [])
                    # Observe the public Leaflet viewport without adding test
                    # instrumentation to the application.
                    context.add_init_script("""document.addEventListener("load", e => {
                        if (!e.target.src?.endsWith("/leaflet.js")) return;
                        L.Map.addInitHook(function () {
                            if (this.getContainer().id === "day-map") {
                                window.testDayMap = this;
                            }
                        });
                    }, true)""")
                    page = context.new_page()
                    page.goto(self.map_url)
                    page.get_by_role("link", name="By day", exact=True).press("Enter")
                    day = page.get_by_label(re.compile(r"^Date"))
                    expect(day).to_have_value("2026-11-02")
                    rows = page.locator(".day-trip")
                    expect(rows).to_have_count(2)
                    browse = page.get_by_role(
                        "navigation", name="Browse dates", exact=True
                    )
                    browse.get_by_role("link", name="Previous day").press("Enter")
                    expect(day).to_have_value("2026-11-01")
                    expect(rows).to_have_count(6)
                    shown = rows.locator('[data-day-toggle][aria-pressed="true"]')
                    expect(shown).to_have_count(6)

                    map_panel = page.locator("[data-day-map]")
                    canvas = page.locator("#day-map")
                    map_element = canvas.element_handle()
                    paths = canvas.locator(".trip-day-path")
                    self.assertEqual(
                        paths.evaluate_all(
                            "paths => new Set(paths.map(p => "
                            "getComputedStyle(p).stroke)).size"
                        ),
                        6,
                    )
                    first_marker = canvas.get_by_role(
                        "button", name="Trip 1, first mapped observation", exact=True
                    )
                    second_marker = canvas.get_by_role(
                        "button", name="Trip 2, first mapped observation", exact=True
                    )
                    expect(first_marker).to_be_visible()
                    expect(second_marker).to_be_visible()
                    toggle = rows.first.locator("[data-day-toggle]")
                    toggle.press("Enter")
                    expect(first_marker).to_have_count(0)
                    expect(second_marker).to_be_visible()
                    toggle.press("Enter")
                    expect(first_marker).to_be_visible()

                    fit = page.get_by_role("button", name="Fit selected trips")
                    fit.press("Enter")
                    for width, height in (
                        (1440, 900),
                        (1440, 1024),
                        (768, 1024),
                        (390, 1024),
                        (390, 844),
                        (390, 600),
                        (320, 844),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        fit.press("Enter")
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"), width
                        )
                        if (width, height) in ((1440, 900), (390, 1024), (390, 600)):
                            # The full map panel must leave room for the list.
                            # At 390x844 that depends on how its captions wrap.
                            sticky = height != 600
                            expect(
                                map_panel, f"Map positioning at {width}x{height}"
                            ).to_have_css("position", "sticky" if sticky else "static")
                            control = rows.last.locator("[data-day-toggle]")
                            stacked_sticky = sticky and width == 390
                            if stacked_sticky:
                                # The map is already sticky on desktop. Wait for
                                # resize to reserve its height above the list.
                                page.wait_for_function(
                                    """([control, panel]) =>
                                        parseFloat(getComputedStyle(control).scrollMarginTop)
                                        >= panel.getBoundingClientRect().height""",
                                    arg=[
                                        control.element_handle(),
                                        map_panel.element_handle(),
                                    ],
                                )
                            control.focus()
                            expect(
                                control, f"Trip control at {width}x{height}"
                            ).to_be_in_viewport(ratio=1)
                            if sticky:
                                expect(
                                    canvas, f"Sticky map at {width}x{height}"
                                ).to_be_in_viewport(ratio=1)
                            else:
                                expect(canvas).not_to_be_in_viewport()
                            if stacked_sticky:
                                self.assertTrue(
                                    control.evaluate(
                                        """(control, panel) =>
                                            control.getBoundingClientRect().top >=
                                            panel.getBoundingClientRect().bottom""",
                                        map_panel.element_handle(),
                                    )
                                )
                                capture_png(
                                    page,
                                    path=self.artifacts
                                    / f"{engine}-trip-day-mobile-scrolled.png",
                                )
                        self.capture(page, engine, f"trip-day-{width}x{height}")
                    page.set_viewport_size({"width": 1440, "height": 900})
                    canvas.get_by_role("button", name="Zoom in").press("Enter")
                    canvas.focus()
                    page.keyboard.press("ArrowRight")
                    expect(
                        page.locator(".leaflet-pan-anim, .leaflet-zoom-anim")
                    ).to_have_count(0)
                    viewport = """() => {
                        const center = testDayMap.getCenter();
                        return [center.lat, center.lng, testDayMap.getZoom()];
                    }"""
                    before = page.evaluate(viewport)
                    page.get_by_role(
                        "navigation", name="Browse dates after trip list"
                    ).get_by_role("link", name="Next day").press("Enter")
                    expect(day).to_have_value("2026-11-02")
                    expect(rows).to_have_count(2)
                    expect(shown).to_have_count(2)
                    self.assertTrue(
                        canvas.evaluate(
                            "(el, previous) => el === previous", map_element
                        )
                    )
                    self.assertEqual(page.evaluate(viewport), before)
                    status = page.locator("[data-day-status]")
                    offscreen = "outside this map area"
                    expect(status).to_contain_text(offscreen)
                    fit.press("Enter")
                    fitted = page.evaluate(viewport)
                    self.assertGreater(fitted[0], 45)
                    expect(status).not_to_contain_text(offscreen)
                    expect(paths).to_have_count(2)
                    self.assertEqual(
                        paths.first.get_attribute("d"), paths.last.get_attribute("d")
                    )
                    rows.first.locator("[data-day-only]").press("Enter")
                    expect(shown).to_have_count(1)
                    expect(first_marker).to_be_visible()
                    expect(second_marker).to_have_count(0)
                    expect(paths).to_have_count(1)
                    page.locator("[data-day-all]").press("Enter")
                    expect(paths).to_have_count(2)
                    expect(second_marker).to_be_visible()
                    self.assertEqual(page.evaluate(viewport), fitted)
                    self.capture(page, engine, "trip-day-next-date")
                    page.go_back()
                    expect(day).to_have_value("2026-11-01")
                    expect(rows).to_have_count(6)
                    # No fragment changes between these entries, so Account must
                    # sync on Back itself, independently of hashchange.
                    page.locator("#day-next").press("Enter")
                    expect(day).to_have_value("2026-11-02")
                    restored_day = re.compile(r"[?&]day=2026-11-01(?:&|$)")
                    requests = []

                    def hold_restored_day(route, *, requests=requests):
                        requests.append(route)

                    page.route(restored_day, hold_restored_day, times=1)
                    with page.expect_request(restored_day):
                        page.go_back()
                    expect(page.locator("#day-navigation-status")).to_have_text(
                        "Loading day…"
                    )
                    expect(
                        page.get_by_role("link", name="Account ·")
                    ).to_have_attribute("href", re.compile(r"day%3D2026-11-01"))
                    expect(day).to_have_value("2026-11-02")
                    self.assertEqual(len(requests), 1)
                    requests[0].continue_()
                    expect(day).to_have_value("2026-11-01")
                    day.fill("2026-11-03")
                    page.get_by_role("button", name="Show day").press("Enter")
                    expect(rows).to_have_count(0)
                    expect(paths).to_have_count(0)
                    self.assertTrue(
                        canvas.evaluate(
                            "(el, previous) => el === previous", map_element
                        )
                    )
                    page.get_by_role("link", name="Account ·").press("Enter")
                    page.get_by_role("link", name="Back to case", exact=True).press(
                        "Enter"
                    )
                    expect(day).to_have_value("2026-11-03")
                    expect(rows).to_have_count(0)
                    context.close()

    def test_day_map_keeps_sources_after_geometry_failure_and_without_javascript(self):
        vehicle = Vehicle.objects.create(case=self.case, make="Long harbour trip")
        records = []
        for index in range(2001):
            record = VehicleLocationEvidence(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=vehicle,
                title=f"Harbour reading {index}",
                latitude="43.64",
                longitude=Decimal("-79.38") + Decimal(index) / 100000,
                observed_at=datetime(2026, 11, 2, 12, tzinfo=UTC)
                + timedelta(seconds=index),
                speed_kmh=25,
            )
            record._prepare_original()
            records.append(record)
        VehicleLocationEvidence.objects.bulk_create(records)
        self.build_trips(vehicle_ids=[vehicle.pk])
        long_trip = saved_trips(self.case, vehicle_id=vehicle.pk).get()
        url = f"{self.map_url}?mode=day&day=2026-11-01"
        with sync_playwright() as playwright:
            for engine in self.engines():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    context = browser.new_context()
                    self.authenticate(context)
                    self.mock_tiles(context, [])
                    page = context.new_page()
                    page.route(
                        re.compile(r"[?&]cursor=[1-9]"),
                        lambda route: route.fulfill(status=503),
                    )
                    page.goto(url)
                    row = page.locator(".day-trip")
                    status = row.locator("[data-day-trip-status]")
                    expect(status).to_contain_text(
                        re.compile(r"could not|unavailable|failed", re.I)
                    )
                    expect(
                        page.locator(".trip-day-path, .trip-day-marker")
                    ).to_have_count(0)
                    expect(row.locator("[data-day-detail]")).to_be_visible()
                    geometry_requests = []
                    page.on(
                        "request",
                        lambda request, seen=geometry_requests: seen.append(
                            request.url
                        ),
                    )
                    page.locator("#day-next").press("Enter")
                    expect(status).to_contain_text("Reported endpoints only")
                    expect(page.locator(".trip-day-marker")).to_have_count(2)
                    expect(page.locator(".trip-day-path")).to_have_count(0)
                    self.assertFalse(
                        any(
                            str(long_trip.pk) in request
                            for request in geometry_requests
                        )
                    )
                    context.close()

                    fallback = browser.new_context(java_script_enabled=False)
                    self.authenticate(fallback)
                    page = fallback.new_page()
                    page.goto(url)
                    row = page.locator(".day-trip")
                    row.locator("[data-day-detail]").press("Enter")
                    expect(
                        page.get_by_role("heading", name="Possible trip", exact=True)
                    ).to_be_visible()
                    page.get_by_role("link", name="Back to trips").press("Enter")
                    expect(
                        row.get_by_role("link", name="0 Example Street")
                    ).to_be_visible()
                    expect(page).to_have_url(re.compile(r"mode=day"))
                    page.locator("#day-next").press("Enter")
                    expect(row).to_contain_text("Long harbour trip")
                    page.locator("#day-next").press("Enter")
                    expect(page.locator(".day-trip")).to_have_count(0)
                    expect(page.get_by_label(re.compile(r"^Date"))).to_have_value(
                        "2026-11-03"
                    )
                    fallback.close()

    def test_trip_preparation_shows_pending_request_and_recovers_after_failure(self):
        prepare_url = self.live_server_url + reverse(
            "geo:prepare_trips", args=(self.case.pk,)
        )
        processing_path = reverse("core:analysis:processing", args=(self.case.pk,))
        vehicles = {}
        for engine in self.engines():
            vehicle = Vehicle.objects.create(case=self.case, make=engine)
            observation = VehicleLocationEvidence(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=vehicle,
                title="Trip preparation source",
                latitude="43.64",
                longitude="-79.38",
                observed_at=datetime(2026, 11, 1, 12, tzinfo=UTC),
            )
            observation._prepare_original()
            VehicleLocationEvidence.objects.bulk_create([observation])
            vehicles[engine] = vehicle
        with sync_playwright() as playwright:
            for engine, vehicle in vehicles.items():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    context = browser.new_context()
                    self.authenticate(context)
                    self.mock_tiles(context, [])
                    page = context.new_page()
                    held = []

                    def hold_request(route, _request, held=held):
                        held.append(route)

                    page.route(f"{prepare_url}**", hold_request)
                    with page.expect_request(f"{prepare_url}**") as automatic:
                        page.goto(f"{self.map_url}?vehicle_id={vehicle.pk}")
                    self.assertEqual(automatic.value.method, "POST")

                    form = page.locator("[data-prepare-trips]")
                    button = form.get_by_role("button", name="Prepare trips")
                    status = form.get_by_role("status")
                    processing = form.get_by_role("link", name="Processing")
                    expect(status).to_have_text("Requesting trip preparation…")
                    expect(button).to_be_disabled()
                    expect(processing).to_have_attribute("href", processing_path)

                    held.pop().fulfill(status=503)
                    expect(status).to_contain_text(
                        "Trip preparation could not be confirmed"
                    )
                    expect(button).to_be_enabled()
                    expect(processing).to_be_visible()

                    page.unroute(f"{prepare_url}**")
                    with page.expect_response(f"{prepare_url}**") as retried:
                        button.click()
                    self.assertEqual(retried.value.status, 200)
                    expect(
                        page.get_by_text(
                            "Preparing trips from the vehicle observations."
                        )
                    ).to_be_visible()

    def test_case_switch_pauses_tiles_on_an_open_map(self):
        settings_url = self.live_server_url + reverse(
            "cases:case_settings", args=(self.case.pk,)
        )

        def capture_settings(page, engine, control, state):
            for width, height in ((1440, 900), (390, 844), (320, 844)):
                page.set_viewport_size({"width": width, "height": height})
                control.scroll_into_view_if_needed()
                expect(control).to_be_in_viewport()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), width
                )
                capture_png(
                    page.locator("#ai-processing"),
                    path=self.artifacts / f"{engine}-basemap-{state}-{width}.png",
                )

        with sync_playwright() as playwright:
            for engine in self.engines():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    context = browser.new_context()
                    self.authenticate(context)
                    tile_requests = []
                    self.mock_tiles(context, tile_requests)
                    page = context.new_page()
                    section = page.locator("[data-case-map]")
                    page.goto(self.map_url)
                    expect(section).to_have_attribute("data-trip-complete", "true")
                    expect(page.locator("[data-map-status]")).to_have_text(
                        "Map loaded."
                    )
                    tile_endpoint = tile_requests[-1].url
                    authorized = context.request.get(tile_endpoint, max_redirects=0)
                    self.assertEqual(authorized.status, 302)
                    self.assertRegex(
                        authorized.headers["location"],
                        r"^https://tile\.openstreetmap\.org/\d+/\d+/\d+\.png$",
                    )

                    settings_page = context.new_page()
                    settings_page.goto(settings_url + "#ai-processing")
                    disable = settings_page.get_by_role(
                        "button", name="Disable external services"
                    )
                    capture_settings(settings_page, engine, disable, "enabled")
                    disable.click()
                    enable = settings_page.get_by_role(
                        "button", name="Enable external services"
                    )
                    expect(enable).to_be_visible()
                    response = context.request.get(tile_endpoint, max_redirects=0)
                    self.assertEqual(response.status, 404)
                    self.assertNotIn("location", response.headers)
                    tile_count = len(tile_requests)
                    page.reload()
                    expect(section).to_have_attribute("data-tile-url", "")
                    expect(section.locator(".leaflet-control-scale")).to_be_visible()
                    expect(
                        page.get_by_text("Background maps are paused for this case.")
                    ).to_be_visible()
                    self.assertEqual(len(tile_requests), tile_count)

                    settings_page.goto(self.detail_url)
                    settings_page.get_by_role(
                        "link", name="Manage external services"
                    ).click()
                    expect(settings_page).to_have_url(settings_url + "#ai-processing")
                    capture_settings(settings_page, engine, enable, "paused")
                    enable.click()
                    expect(disable).to_be_visible()
                    self.assertEqual(
                        context.request.get(tile_endpoint, max_redirects=0).status, 404
                    )
                    page.reload()
                    expect(page.locator("[data-map-status]")).to_have_text(
                        "Map loaded."
                    )
                    self.assertNotEqual(tile_requests[-1].url, tile_endpoint)
                    context.close()

    def test_poi_marker_content_is_text_even_when_it_contains_markup(self):
        markup = '<img src=x onerror="window.pandectInjected=true">'
        points = [
            {
                "number": markup,
                "title": markup,
                "latitude": 43.64,
                "longitude": -79.38,
                "url": "/",
            }
        ]
        unsafe_urls = (
            "javascript:window.pandectInjected=true",
            "data:text/html,<script>window.pandectInjected=true</script>",
            "https://unrelated.example.test/",
            "http://[invalid",
        )
        points.extend(
            {
                "number": f"unsafe-{index}",
                "title": "Unsafe source link",
                "latitude": 43.64 + (index + 1) / 100,
                "longitude": -79.38,
                "url": url,
            }
            for index, url in enumerate(unsafe_urls)
        )
        with (
            patch(
                "geo.map_views.poi_map_data",
                return_value=(Paginator([], 100).page(1), points, ""),
            ),
            sync_playwright() as playwright,
        ):
            for engine in self.engines():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    context = browser.new_context()
                    self.authenticate(context)
                    self.mock_tiles(context, [])
                    page = context.new_page()
                    page.goto(self.map_url)
                    marker = page.locator(".case-map-poi").first
                    expect(marker.locator("b")).to_have_text(markup)
                    expect(marker.locator("img")).to_have_count(0)
                    marker.click()
                    popup = page.locator(".leaflet-popup-content")
                    expect(popup.locator("a")).to_have_text(f"{markup}. {markup}")
                    expect(popup.locator("img")).to_have_count(0)
                    for index in range(len(unsafe_urls)):
                        page.locator(".case-map-poi").nth(index + 1).dispatch_event(
                            "click"
                        )
                        expect(popup.locator("a")).not_to_have_attribute("href")
                    self.assertIsNone(page.evaluate("window.pandectInjected"))

    def test_trip_endpoint_restores_paged_vehicle_observations(self):
        profile = self.live_server_url + reverse(
            "vehicle:detail", args=(self.case.pk, self.vehicle.pk), query={"q": "van"}
        )
        with sync_playwright() as playwright:
            for engine in self.engines():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    context = browser.new_context()
                    self.authenticate(context)
                    self.mock_tiles(context, [])
                    page = context.new_page()
                    page.goto(profile)
                    page.locator('[aria-labelledby="locations-heading"] summary').press(
                        "Enter"
                    )
                    page.get_by_role("link", name="Next observations").press("Enter")
                    expect(page.locator("#locations-heading")).to_be_focused()
                    trip = page.locator(f"#trip-{self.trip.pk}")
                    trip.locator(".trip-route a").first.press("Enter")
                    page.get_by_role("link", name="Back to vehicle", exact=True).press(
                        "Enter"
                    )
                    expect(page).to_have_url(
                        profile + f"&locations_page=2#trip-{self.trip.pk}"
                    )
                    expect(trip).to_be_focused()
                    expect(trip).to_be_in_viewport()
                    expect(
                        page.get_by_role("link", name="Previous observations")
                    ).to_be_visible()
                    context.close()

    def test_account_returns_to_second_trip_observation_page(self):
        with sync_playwright() as playwright:
            for engine in self.engines():
                browser = getattr(playwright, engine).launch()
                for javascript in (False, True):
                    with self.subTest(engine=engine, javascript=javascript):
                        context = browser.new_context(java_script_enabled=javascript)
                        self.authenticate(context)
                        self.mock_tiles(context, [])
                        page = context.new_page()
                        page.goto(self.detail_url)
                        page.get_by_role("link", name="Next observations").press(
                            "Enter"
                        )
                        page.wait_for_url(self.detail_url + "?sources_page=2#trip-list")
                        first = page.locator(".map-location-list > li").first
                        expect(first).to_contain_text("50 Example Street")
                        page.get_by_role("link", name="Account ·").press("Enter")
                        page.get_by_role("link", name="Back to case", exact=True).press(
                            "Enter"
                        )
                        expect(first).to_contain_text("50 Example Street")
                        context.close()
                browser.close()

    def test_complete_trip_keyboard_sources_and_responsive_layouts(self):
        speed_colors = ["8,125,114", "52,102,198", "186,77,35", "96,110,128"]
        with sync_playwright() as playwright:
            for engine in self.engines():
                browser = getattr(playwright, engine).launch()
                context = browser.new_context(
                    viewport={"width": 1440, "height": 900}, reduced_motion="reduce"
                )
                self.authenticate(context)
                requests = []
                self.mock_tiles(context, requests)
                page = context.new_page()
                errors = []
                page.on(
                    "pageerror", lambda error, errors=errors: errors.append(str(error))
                )
                home = reverse("core:analysis:index", args=(self.case.pk,))
                page.goto(self.live_server_url + home)
                page.get_by_role("navigation", name="Case destinations").get_by_role(
                    "link", name="Trips", exact=True
                ).press("Enter")
                expect(page.locator("[data-case-map]")).to_have_attribute(
                    "data-trip-complete", "true"
                )
                expect(page.locator("[data-case-map]")).to_have_attribute(
                    "data-trip-sources", "505"
                )
                expect(page.locator(".trip-path-canvas")).to_have_count(1)
                expect(
                    page.get_by_text("Raw location excluded from trip map")
                ).to_have_count(0)
                expect(page.locator("[data-trip-status]")).to_contain_text("505 of 505")
                expect(page.locator("[data-trip-status]")).to_have_class("sr-only")
                expect(page.locator("[data-live-refresh]")).to_have_count(0)
                expect(
                    page.get_by_text("Line color and pattern show reported speed")
                ).to_be_visible()
                # The synthetic observations lie on a straight eastbound line.
                # Read the colored bands in order and count protruding arrow shapes.
                path = page.locator(".trip-path-canvas").evaluate(
                    """(canvas, speedColors) => {
                    const scale = window.devicePixelRatio;
                    const leftToRight = new Set();
                    const colors = new Set(speedColors);
                    const { width, height } = canvas;
                    const radius = Math.ceil(10 * scale);
                    const strip = canvas.getContext("2d").getImageData(
                        0, Math.floor(height / 2) - radius, width, radius * 2 + 1
                    );
                    let arrows = 0;
                    const runs = {};
                    let previousBand;
                    let previousColumnHadArrow = false;
                    for (let x = 0; x < strip.width; x++) {
                        let arrow = false;
                        let band;
                        for (let y = 0; y < strip.height; y++) {
                            const offset = (y * strip.width + x) * 4;
                            if (strip.data[offset + 3] < 240) continue;
                            const rgb = strip.data.subarray(offset, offset + 3)
                                .join(",");
                            if (colors.has(rgb)) {
                                leftToRight.add(rgb);
                                band = rgb;
                            }
                            if (Math.abs(y - radius) > 3 * scale) arrow = true;
                        }
                        if (arrow && !previousColumnHadArrow) arrows++;
                        previousColumnHadArrow = arrow;
                        if (band && band !== previousBand) {
                            runs[band] = (runs[band] || 0) + 1;
                        }
                        previousBand = band;
                    }
                    return { colors: [...leftToRight], arrows, runs };
                }""",
                    speed_colors,
                )
                self.assertEqual(path["colors"], speed_colors)
                self.assertGreaterEqual(path["arrows"], 2)
                self.assertGreater(path["runs"][speed_colors[1]], 2)
                self.assertGreater(path["runs"][speed_colors[2]], 2)
                self.assertGreater(path["runs"][speed_colors[3]], 2)
                show = page.get_by_role("button", name="Fit trip", exact=True)
                show.focus()
                page.keyboard.press("Enter")
                canvas = page.locator("#investigation-map")
                canvas.focus()
                page.keyboard.press("ArrowRight")
                page.keyboard.press("+")
                expect(page.locator("[data-case-map]")).to_have_attribute(
                    "data-trip-complete", "true"
                )
                self.assertTrue(requests)
                self.assertTrue(
                    all(
                        re.fullmatch(
                            re.escape(self.live_server_url)
                            + r"/cases/[\da-f-]+/map/tiles/[\da-f-]+/"
                            r"\?z=\d+&x=\d+&y=\d+",
                            request.url,
                        )
                        and request.method == "GET"
                        and request.post_data is None
                        for request in requests
                    )
                )
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    expect(page.get_by_label("Vehicle", exact=True)).to_be_visible()
                    expect(
                        page.get_by_label(re.compile(r"^Jump to date"))
                    ).to_be_visible()
                    page.wait_for_function("""() => {
                        const map = document.querySelector("#investigation-map");
                        const drawing = map.querySelector(".trip-path-canvas");
                        return drawing.style.width === `${map.clientWidth}px`
                            && drawing.style.height === `${map.clientHeight}px`;
                    }""")
                    show.click()
                    expect(page.locator("[data-case-map]")).to_have_attribute(
                        "data-trip-complete", "true"
                    )
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width
                    )
                    self.capture(page, engine, f"trip-map-{width}x{height}")
                page.emulate_media(color_scheme="dark")
                self.capture(page, engine, "trip-map-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "trip-map-forced-colors")
                    page.emulate_media(forced_colors="none")
                page.locator(".trip-list").get_by_role(
                    "link", name=re.compile("Synthetic van")
                ).click()
                expect(
                    page.get_by_role("heading", name="Possible trip", exact=True)
                ).to_be_visible()
                outcome = page.get_by_role("region", name="Synthetic van", exact=True)
                expect(
                    outcome.get_by_role("link", name="0 Example Street")
                ).to_be_visible()
                expect(
                    outcome.get_by_role("link", name="504 Example Street")
                ).to_be_visible()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width
                    )
                    self.capture(page, engine, f"trip-outcome-{width}x{height}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                expect(page.locator(".trip-speed-key")).to_be_visible()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 320
                )
                page.evaluate("document.documentElement.style.fontSize = ''")
                expect(
                    page.get_by_role("heading", name="Trip observations", exact=True)
                ).to_be_visible()
                expect(page.locator(".map-location-list > li")).to_have_count(50)
                expect(page.locator(".map-location-list > li").first).to_contain_text(
                    "Reported speed 0 km/h"
                )
                page.get_by_role("link", name="Next observations").click()
                page.wait_for_url(
                    re.compile(r"[?&]sources_page=2(?:&[^#]*)?#trip-list$"),
                    wait_until="load",
                )
                expect(page.locator(".map-location-list > li").first).to_contain_text(
                    "50 Example Street"
                )
                page.locator(".map-location-list a").first.press("Enter")
                expect(
                    page.get_by_role(
                        "heading", name="Synthetic trip source 50", exact=True
                    )
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="View possible trip")
                ).to_have_attribute(
                    "href",
                    reverse("geo:trip_detail", args=(self.case.pk, self.trip.pk)),
                )
                page.go_back()
                expect(page.locator(".map-location-list > li").first).to_contain_text(
                    "50 Example Street"
                )
                first = page.locator(".map-location-list > li").first
                first.get_by_role("link", name="50 Example Street").press("Enter")
                page.get_by_role("link", name="Back to trip", exact=True).press("Enter")
                expect(page).to_have_url(
                    re.compile(r"sources_page=2[^#]*#trip-observation-")
                )
                expect(first).to_be_focused()
                self.assertEqual(errors, [])
                context.close()
                browser.close()

    def test_stale_geometry_cache_fetches_current_reported_positions(self):
        vehicle = Vehicle.objects.create(case=self.case, make="Small synthetic van")
        for index in range(2):
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=vehicle,
                title=f"Reported position {index + 1}",
                latitude="43.64",
                longitude=Decimal("-79.38") + Decimal(index) / 100,
                observed_at=datetime(2026, 11, 1, 12, tzinfo=UTC)
                + timedelta(minutes=index),
            )
        self.build_trips(vehicle_ids=[vehicle.pk])
        trip = saved_trips(self.case).get(vehicle=vehicle)
        url = self.live_server_url + reverse(
            "geo:trip_detail", args=(self.case.pk, trip.pk)
        )
        recheck = re.compile(r"/map/trips/.+/\?recheck=1")
        with sync_playwright() as playwright:
            for engine in self.engines():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    context = browser.new_context(reduced_motion="reduce")
                    self.authenticate(context)
                    self.mock_tiles(context, [])
                    page = context.new_page()
                    # The initial fit schedules its own replay. Let it finish
                    # before rejecting the cache on a subsequent user zoom.
                    page.goto(url)
                    status = page.locator("[data-trip-status]")
                    expect(status).to_contain_text("2 of 2")
                    map_section = page.locator("[data-case-map]")
                    expect(map_section).to_have_attribute("data-trip-complete", "true")
                    while_rechecking = []
                    while_reloading = []

                    def reject_cache(
                        route, *, snapshots=while_rechecking, page=page, status=status
                    ):
                        try:
                            expect(status).to_have_text(
                                "Loading the complete trip path…"
                            )
                            expect(status).to_be_visible()
                            has_pixels = page.locator(".trip-path-canvas").evaluate(
                                """canvas => {
                                    const {width, height} = canvas;
                                    if (!width || !height) return false;
                                    const context = canvas.getContext('2d');
                                    const pixels = context.getImageData(
                                        0, 0, width, height
                                    );
                                    return pixels.data.some(
                                        (value, index) => index % 4 === 3 && value
                                    );
                                }"""
                            )
                            snapshots.append(
                                (
                                    page.locator("[data-case-map]").get_attribute(
                                        "data-trip-complete"
                                    ),
                                    page.locator(".trip-path-canvas").is_hidden(),
                                    has_pixels,
                                )
                            )
                        finally:
                            route.fulfill(status=409)

                    def check_reload(
                        route, *, snapshots=while_reloading, status=status, page=page
                    ):
                        snapshots.append(
                            (
                                status.inner_text(),
                                page.locator(".case-map-endpoint").count(),
                            )
                        )
                        route.continue_()

                    page.route(recheck, reject_cache)
                    page.route(url + "?cursor=0", check_reload)
                    with (
                        page.expect_response(
                            lambda response: (
                                recheck.search(response.url) and response.status == 409
                            )
                        ),
                        page.expect_response(
                            lambda response: (
                                response.url == url + "?cursor=0"
                                and response.status == 200
                            )
                        ),
                    ):
                        page.get_by_role("button", name="Zoom in").click()
                    self.assertTrue(while_rechecking)
                    for pending in while_rechecking:
                        self.assertEqual(pending, ("false", True, False))
                    self.assertTrue(while_reloading)
                    for pending in while_reloading:
                        self.assertEqual(
                            pending, ("Loading the complete trip path…", 0)
                        )
                    expect(status).to_contain_text("2 of 2")
                    expect(map_section).to_have_attribute("data-trip-complete", "true")
                    context.close()

    def test_fallback_trip_tools_tiles_and_geometry_failure(self):
        with sync_playwright() as playwright:
            for engine in self.engines():
                browser = getattr(playwright, engine).launch()
                context = browser.new_context(
                    java_script_enabled=False, viewport={"width": 390, "height": 844}
                )
                self.authenticate(context)
                page = context.new_page()
                page.goto(self.map_url)
                vehicle = page.get_by_label("Vehicle", exact=True)
                day = page.get_by_label(re.compile(r"^Jump to date"))
                expect(vehicle).to_be_visible()
                expect(day).to_be_visible()
                expect(page.get_by_label("Search POIs", exact=True)).to_be_hidden()
                vehicle.select_option(str(self.vehicle.pk))
                day.fill("2026-11-01")
                page.get_by_role("button", name="Show trips", exact=True).press("Enter")
                expect(page).to_have_url(re.compile(r"#trip-day-result$"))
                expect(vehicle).to_have_value(str(self.vehicle.pk))
                expect(vehicle).to_be_visible()
                expect(day).to_have_value("2026-11-01")
                expect(page.locator("#trip-day-result")).to_contain_text(
                    "Synthetic van"
                )
                self.capture(page, engine, "trips-jump-no-js", wait_for_trip=False)
                trips = page.get_by_role("region", name="Possible trips", exact=True)
                self.assertTrue(
                    trips.evaluate("""element => Boolean(
                    element.compareDocumentPosition(document.querySelector('[data-case-map]'))
                    & Node.DOCUMENT_POSITION_PRECEDING
                )""")
                )
                page.locator(".trip-list").get_by_role(
                    "link", name=re.compile("Synthetic van")
                ).click()
                expect(
                    page.get_by_role(
                        "region", name="Synthetic van", exact=True
                    ).get_by_role("link", name="0 Example Street", exact=True)
                ).to_be_visible()
                self.capture(page, engine, "trip-no-js")
                page.get_by_role("link", name="Back to trips", exact=True).press(
                    "Enter"
                )
                expect(vehicle).to_have_value(str(self.vehicle.pk))
                expect(day).to_have_value("2026-11-01")
                context.close()
                context = browser.new_context(viewport={"width": 390, "height": 844})
                self.authenticate(context)
                self.mock_tiles(context, [])
                context.route(
                    "**/map/trips/**",
                    lambda route: (
                        route.fulfill(status=503, body="unavailable")
                        if route.request.headers.get("accept") == "application/json"
                        else route.continue_()
                    ),
                )
                page = context.new_page()
                page.goto(self.map_url)
                expect(page.locator("[data-trip-status]")).to_contain_text(
                    "could not load"
                )
                expect(
                    page.locator(".trip-list").get_by_role(
                        "link", name=re.compile("Synthetic van")
                    )
                ).to_be_visible()
                self.capture(page, engine, "trip-geometry-failure", wait_for_trip=False)
                context.close()
                browser.close()

    def test_person_pois_from_map_and_without_javascript(self):
        publish = self.enterContext(indexed(self.case, []))
        with sync_playwright() as playwright:
            for engine in self.engines():
                browser = getattr(playwright, engine).launch()
                context = browser.new_context(
                    viewport={"width": 1440, "height": 900}, reduced_motion="reduce"
                )
                self.authenticate(context)

                def serve(route):
                    if route.request.url.startswith(self.live_server_url + "/"):
                        route.continue_()
                    else:
                        route.fulfill(
                            status=200, content_type="image/png", body=self.tile
                        )

                context.route("**/*", serve)
                page = context.new_page()
                errors = []
                page.on(
                    "pageerror", lambda error, errors=errors: errors.append(str(error))
                )
                filters = "?q=Alex+Example"
                filtered_map = self.map_url + filters
                filtered_trip = self.detail_url + filters
                page.goto(filtered_trip)
                canvas = page.locator("#investigation-map")
                canvas.click(position={"x": 100, "y": 100})
                page.get_by_role("link", name="Add POI here", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Add POI", exact=True)
                ).to_be_visible()
                self.assertTrue(page.get_by_label("Latitude", exact=True).input_value())
                self.assertTrue(
                    page.get_by_label("Longitude", exact=True).input_value()
                )
                expect(
                    page.get_by_role("link", name="Cancel", exact=True)
                ).to_have_attribute(
                    "href",
                    filtered_trip.removeprefix(self.live_server_url) + "#map-heading",
                )
                page.get_by_label("Person", exact=True).select_option(
                    str(self.person.pk)
                )
                page.get_by_label("Latitude", exact=True).fill("43.642")
                page.get_by_label("Longitude", exact=True).fill("-79.382")
                page.get_by_label("Source / citation", exact=True).fill(
                    "Synthetic POI source"
                )
                page.get_by_role("button", name="Add POI", exact=True).focus()
                page.keyboard.press("Enter")
                expect(
                    page.get_by_role("heading", name="Home · Alex Example", exact=True)
                ).to_be_visible()
                expect(page.locator(".message[role=status]")).to_contain_text(
                    "POI added"
                )
                page.get_by_role("link", name="Edit POI", exact=True).click()
                page.get_by_label("POI type", exact=True).select_option("custom")
                page.get_by_label("Custom label", exact=True).fill("")
                page.get_by_role("button", name="Save changes", exact=True).click()
                expect(page.locator("[data-error-summary]")).to_be_focused()
                expect(
                    page.get_by_label("Source / citation", exact=True)
                ).to_have_value("Synthetic POI source")
                page.get_by_label("Custom label", exact=True).fill(
                    f"Meeting place {engine}"
                )
                latitude_field = page.get_by_label("Latitude", exact=True)
                longitude_field = page.get_by_label("Longitude", exact=True)
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    page.wait_for_function(
                        "width => window.innerWidth === width", arg=width
                    )
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width
                    )
                    expect(latitude_field).to_be_visible()
                    expect(longitude_field).to_be_visible()
                    # Sample one layout so WebKit scrolling cannot shift just one box.
                    latitude, longitude = latitude_field.evaluate("""latitude => [
                        latitude.getBoundingClientRect().toJSON(),
                        latitude.form.elements.longitude.getBoundingClientRect().toJSON(),
                    ]""")
                    if width >= 768:
                        self.assertEqual(latitude["y"], longitude["y"])
                        self.assertLess(latitude["x"], longitude["x"])
                    else:
                        self.assertEqual(latitude["x"], longitude["x"])
                        self.assertLess(latitude["y"], longitude["y"])
                    self.capture(page, engine, f"poi-form-{width}x{height}")
                page.get_by_role("button", name="Save changes", exact=True).click()
                label = f"Meeting place {engine} · Alex Example"
                expect(
                    page.get_by_role("heading", name=label, exact=True)
                ).to_be_visible()
                self.in_database(
                    lambda: PointOfInterest.objects.get_or_create(
                        person=self.person,
                        kind="work",
                        defaults={
                            "latitude": "43.642",
                            "longitude": "-79.382",
                            "created_by": self.owner,
                        },
                    )
                )
                self.in_database(
                    lambda: publish(
                        [
                            ("record", "poi", key)
                            for key in PointOfInterest.objects.filter(
                                person=self.person
                            ).values_list("pk", flat=True)
                        ]
                    )
                )
                page.get_by_role("link", name="Back to trip", exact=True).click()
                page.wait_for_url(
                    filtered_trip + "#map-heading", wait_until="domcontentloaded"
                )
                page.goto(filtered_map)
                page.bring_to_front()
                show = page.get_by_role(
                    "button", name=f"Show on map · {label}", exact=True
                )
                show.scroll_into_view_if_needed()
                show.press("Enter")
                first_link = page.locator(".leaflet-popup-content a[href]").first
                expect(first_link).to_be_focused()
                page.keyboard.press("Escape")
                expect(show).to_be_focused()
                show.press("Enter")
                expect(page.locator(".leaflet-popup-content")).to_contain_text("POI")
                expect(page.locator(".leaflet-popup-content")).to_contain_text(label)
                expect(
                    page.locator(".leaflet-popup-content").get_by_role(
                        "link", name=re.compile("Work · Alex Example")
                    )
                ).to_be_visible()
                group = page.get_by_role(
                    "button", name=re.compile(r"^\d+ investigator POIs at P\d+$")
                )
                expect(group).to_have_count(1)
                expect(group.locator("b")).to_have_text(re.compile(r"^×\d+$"))
                self.assertGreaterEqual(page.locator(".case-map-poi").count(), 1)
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                    (844, 390),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width
                    )
                    page.wait_for_function("""() => {
                        const popup = document.querySelector('.leaflet-popup')
                          .getBoundingClientRect();
                        const zoom = document.querySelector('.leaflet-control-zoom')
                          .getBoundingClientRect();
                        return popup.top >= zoom.bottom ||
                          popup.left >= zoom.right || popup.right <= zoom.left;
                    }""")
                    self.capture(page, engine, f"poi-map-{width}x{height}")
                page.emulate_media(color_scheme="dark")
                self.capture(page, engine, "poi-map-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "poi-map-forced-colors")
                    page.emulate_media(forced_colors="none")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 844
                )
                self.capture(page, engine, "poi-map-enlarged-text")
                self.assertEqual(errors, [])
                page.goto(filtered_map)
                show.scroll_into_view_if_needed()
                show.press("Enter")
                page.locator(".leaflet-popup-content").get_by_role(
                    "link", name=re.compile(re.escape(label))
                ).click()
                page.get_by_role("link", name="Back to map", exact=True).click()
                expect(page).to_have_url(filtered_map + "#map-heading")
                context.close()
                # Add and delete also work without the map library or JavaScript.
                context = browser.new_context(
                    java_script_enabled=False, viewport={"width": 390, "height": 844}
                )
                self.authenticate(context)
                page = context.new_page()
                person_url = self.live_server_url + reverse(
                    "people:detail", args=(self.case.pk, self.person.pk)
                )
                filtered_person = person_url + "?q=Alex&page=2"
                page.goto(filtered_person)
                page.get_by_role("link", name=label, exact=True).click()
                page.get_by_role("link", name="Back to person", exact=True).click()
                expect(page).to_have_url(filtered_person + "#poi-list")
                page.get_by_role("link", name="Add POI", exact=True).click()
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(page).to_have_url(filtered_person + "#poi-list")
                page.get_by_role("link", name="Add POI", exact=True).press("Enter")
                expect(page.get_by_label("Person", exact=True)).to_have_value(
                    str(self.person.pk)
                )
                page.get_by_label("POI type", exact=True).select_option("work")
                page.get_by_label("Latitude", exact=True).fill("43.65")
                page.get_by_label("Longitude", exact=True).fill("-79.39")
                page.get_by_role("button", name="Add POI", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Work · Alex Example", exact=True)
                ).to_be_visible()
                work_detail = page.url
                self.capture(page, engine, "poi-detail-no-js")
                page.locator("summary").filter(has_text="Record details").focus()
                page.locator("summary").filter(has_text="Record details").press("Enter")
                page.get_by_role("link", name="Delete POI", exact=True).click()
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(page).to_have_url(work_detail)
                page.locator("summary").filter(has_text="Record details").press("Enter")
                page.get_by_role("link", name="Delete POI", exact=True).press("Enter")
                page.get_by_label(
                    "I understand this permanently deletes this POI.", exact=True
                ).check()
                page.get_by_role(
                    "button", name="Permanently delete POI", exact=True
                ).click()
                expect(
                    page.get_by_role("heading", name="Alex Example", exact=True)
                ).to_be_visible()
                expect(page).to_have_url(filtered_person + "#poi-list")
                expect(page.locator(".message[role=status]")).to_contain_text(
                    "POI deleted"
                )
                context.close()
                browser.close()

    @override_settings(**LOCAL_GEOCODER)
    def test_address_trip_maps_selected_estimate(self):
        vehicle = Vehicle.objects.create(case=self.case, make="Synthetic address van")
        records = [
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=vehicle,
                title=f"Address source {index}",
                address=f"{index + 10} Synthetic Avenue",
                observed_at=datetime(2026, 11, 2, 12, index, tzinfo=UTC),
            )
            for index in range(2)
        ]
        self.build_trips(vehicle_ids=[vehicle.pk])
        trip = saved_trips(self.case, vehicle_id=vehicle.pk).get()
        trip_url = self.live_server_url + reverse(
            "geo:trip_detail", args=(self.case.pk, trip.pk)
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "geocode_locations",
            [{"kind": "vehicle-location", "id": str(item.pk)} for item in records],
            parameters={"reverse": False},
        )
        with patch.object(
            Geocoder,
            "lookup",
            side_effect=[
                [
                    {
                        "latitude": 43.65,
                        "longitude": -79.39,
                        "address": "Synthetic first estimate",
                        "reference_id": "way:1",
                    }
                ],
                [
                    {
                        "latitude": 43.66,
                        "longitude": -79.40,
                        "address": "Synthetic last estimate",
                        "reference_id": "way:2",
                    }
                ],
            ],
        ):
            process_run(str(run.pk))
        estimate_url = finding_url(self.case.pk, run.pk, 0)
        with sync_playwright() as playwright:
            for engine in self.engines():
                with self.subTest(engine=engine):
                    self.check_selected_estimate_on_map(
                        playwright, engine, run, trip_url, estimate_url
                    )

    def check_selected_estimate_on_map(
        self, playwright, engine, run, trip_url, estimate_url
    ):
        with self.map_browser(playwright, engine) as browser:
            self.in_database(
                lambda: set_address_estimate(
                    self.owner, self.case.pk, run.pk, 0, use=False
                )
            )
            context = browser.new_context(viewport={"width": 390, "height": 844})
            self.authenticate(context)
            self.mock_tiles(context, [])
            page = context.new_page()
            page.goto(trip_url)
            expect(page.locator("[data-trip-status]")).to_contain_text(
                "No mapped positions"
            )
            expect(page.locator(".case-map-endpoint")).to_have_count(0)
            expect(
                page.get_by_text("No saved findings cite these observations.")
            ).to_be_visible()
            page.get_by_role(
                "link", name="Show address-only observations", exact=True
            ).click()
            # The map appears above the lookup links on window load.
            page.wait_for_url(trip_url + "?view=estimates#trip-list")
            expect(
                page.get_by_role(
                    "heading", name="Address-only observations", exact=True
                )
            ).to_be_visible()
            lookup = page.get_by_role(
                "link", name="Open address lookup", exact=True
            ).and_(page.locator(f'a[href="{estimate_url}"]'))
            lookup.click()
            expect(page).to_have_url(self.live_server_url + estimate_url)
            page.get_by_role("button", name="Use this estimate", exact=True).click()
            expect(
                page.get_by_role("button", name="Stop using this estimate", exact=True)
            ).to_be_visible()
            page.goto(trip_url)
            expect(page.locator("[data-trip-status]")).to_contain_text("1 of 2")
            expect(page.locator("[data-trip-status]")).not_to_have_class("sr-only")
            expect(page.locator(".case-map-endpoint")).to_have_count(1)
            expect(
                page.locator(".map-location-list").get_by_text(
                    "Selected address estimate", exact=False
                )
            ).to_be_visible()
            self.capture(page, engine, "trip-selected-estimate")
            self.in_database(
                lambda: set_address_estimate(
                    self.owner, self.case.pk, run.pk, 0, use=False
                )
            )
            with page.expect_response(
                lambda response: (
                    response.url.startswith(f"{trip_url}?cursor=0")
                    and response.status == 200
                )
            ):
                page.get_by_role("button", name="Zoom out", exact=True).press("Enter")
            expect(page.locator("[data-trip-status]")).to_contain_text(
                "No mapped positions"
            )
            expect(page.locator(".case-map-endpoint")).to_have_count(0)
            context.close()

    @override_settings(**LOCAL_GEOCODER)
    def test_isolated_positions_and_trip_fit_keep_sources_accessible(self):
        vehicle = Vehicle.objects.create(case=self.case, make="Synthetic coverage van")
        PointOfInterest.objects.create(
            person=self.person,
            kind="custom",
            custom_label="Distant office",
            latitude="45.51",
            longitude="-73.57",
            created_by=self.owner,
        )
        coordinates = (
            ("43.640", "-79.395"),
            (None, None),
            ("43.644", "-79.388"),
            (None, None),
            (None, None),
            (None, None),
            ("43.641", "-79.381"),
        )
        records = [
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=vehicle,
                title=f"Synthetic coverage source {index}",
                address=(
                    "16 Example Pier Drive, HarbourMaintenanceAndDispatchBuilding"
                    if index == 6
                    else f"{10 + index} Example Pier Drive"
                ),
                latitude=latitude,
                longitude=longitude,
                observed_at=datetime(2026, 11, 2, 12, tzinfo=UTC)
                + timedelta(seconds=30 * index),
                speed_kmh=25,
            )
            for index, (latitude, longitude) in enumerate(coordinates)
        ]
        self.build_trips(vehicle_ids=[vehicle.pk])
        trip = saved_trips(self.case, vehicle_id=vehicle.pk).get()
        self.assertEqual(trip.source_count, len(records))
        trip_url = self.live_server_url + reverse(
            "geo:trip_detail", args=(self.case.pk, trip.pk)
        )
        source = records[4]
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "geocode_locations",
            [{"kind": "vehicle-location", "id": str(source.pk)}],
            parameters={"reverse": False},
        )
        with patch.object(
            Geocoder,
            "lookup",
            return_value=[
                {
                    "latitude": 43.638,
                    "longitude": -79.385,
                    "address": source.address,
                    "granularity": "house",
                    "reference_id": "node:14",
                }
            ],
        ):
            process_run(run.pk)
        set_address_estimate(self.owner, self.case.pk, run.pk, 0, use=True)
        source_url = reverse(
            "core:evidence:detail", args=(self.case.pk, "vehicle-location", source.pk)
        )
        endpoint_distance = """() => {
            const [first, last] = document.querySelectorAll(".case-map-endpoint");
            const firstX = first.getBoundingClientRect().x;
            return Math.abs(firstX - last.getBoundingClientRect().x);
        }"""
        with sync_playwright() as playwright:
            for engine in self.engines():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    context = browser.new_context(
                        viewport={"width": 1440, "height": 900}
                    )
                    self.authenticate(context)
                    self.mock_tiles(context, [])
                    page = context.new_page()
                    page.goto(trip_url)
                    estimate = page.get_by_role(
                        "button", name="Address estimate", exact=True
                    )
                    expect(estimate).to_be_visible()
                    expect(
                        page.get_by_role("button", name="Reported position", exact=True)
                    ).to_be_visible()
                    expect(page.locator("[data-trip-legend]")).to_be_hidden()
                    expect(page.locator("[data-trip-status]")).to_contain_text(
                        "4 of 7 observations mapped, including 1 address estimate"
                    )
                    page.wait_for_function(f"() => ({endpoint_distance})() > 100")
                    page.get_by_role(
                        "button", name="Fit trip and places on this page", exact=True
                    ).click()
                    page.wait_for_function(f"() => ({endpoint_distance})() < 10")
                    page.get_by_role("button", name="Fit trip", exact=True).click()
                    page.wait_for_function(f"() => ({endpoint_distance})() > 100")
                    expect(estimate).to_be_visible()
                    estimate.focus()
                    marker = estimate.element_handle()
                    with page.expect_response(
                        lambda response: response.url.startswith(trip_url + "?cursor=0")
                    ):
                        page.get_by_role(
                            "button", name="Zoom out", exact=True
                        ).evaluate("(button) => button.click()")
                    expect(page.locator("[data-case-map]")).to_have_attribute(
                        "data-trip-complete", "true"
                    )
                    expect(estimate).to_be_focused()
                    self.assertTrue(
                        estimate.evaluate("(el, old) => el === old", marker)
                    )
                    estimate.press("Enter")
                    evidence = page.locator(".leaflet-popup-content").get_by_role(
                        "link", name="View source observation", exact=True
                    )
                    expect(evidence).to_have_attribute(
                        "href", self.live_server_url + source_url
                    )
                    expect(evidence).to_be_focused()
                    self.capture(page, engine, "trip-isolated-positions")
                    page.keyboard.press("Escape")
                    expect(estimate).to_be_focused()
                    page.goto(f"{self.map_url}?preview={self.trip.pk}")
                    row = page.locator(f"#trip-{trip.pk}")
                    row.get_by_role("link", name=re.compile("^Preview on map")).press(
                        "Enter"
                    )
                    current = row.get_by_role(
                        "link", name="Selected preview", exact=True
                    )
                    expect(current).to_have_attribute(
                        "aria-current", re.compile(r"^(true|location)$")
                    )
                    preview = page.locator("#map-preview")
                    for record in (records[0], records[-1]):
                        original = reverse(
                            "core:evidence:detail",
                            args=(self.case.pk, "vehicle-location", record.pk),
                        )
                        expect(
                            preview.get_by_role("link", name=record.address, exact=True)
                        ).to_have_attribute(
                            "href",
                            re.compile(rf"^{re.escape(original)}\?source_return="),
                        )
                    expect(page.locator("[data-trip-status]")).to_contain_text(
                        "4 of 7 observations mapped"
                    )
                    self.capture(page, engine, "trip-history-selection")
                    page.set_viewport_size({"width": 320, "height": 844})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 320
                    )
                    page.get_by_role("link", name="View map", exact=True).press("Enter")
                    expect(
                        page.get_by_role("button", name="Fit trip", exact=True)
                    ).to_be_in_viewport()
                    expect(page.locator("#investigation-map")).to_be_in_viewport(
                        ratio=0.5
                    )
                    current.press("Enter")
                    expect(preview).to_be_in_viewport()
                    preview.get_by_role("link", name="Open trip").press("Enter")
                    page.get_by_role("link", name="Back to trips").press("Enter")
                    expect(page).to_have_url(re.compile(f"#trip-{trip.pk}$"))
                    expect(current).to_be_visible()
                    context.close()

    @override_settings(**LOCAL_GEOCODER)
    def test_flagged_pin_breaks_both_sides_at_geometry_page_boundary(self):
        vehicle = Vehicle.objects.create(case=self.case, make="Synthetic flagged van")
        start = datetime(2026, 11, 2, 12, tzinfo=UTC)
        returned_address = "509 Synthetic Avenue, Example City, Ontario K1A 0A2"
        records = []
        for index in range(501):
            flagged = index == 499
            item = VehicleLocationEvidence(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=vehicle,
                title=f"Flagged trip source {index}",
                address=(
                    "509 Synthetic Avenue, Example City, Ontario K1A 0A1"
                    if flagged
                    else f"{index + 10} Synthetic Avenue"
                ),
                latitude=None if flagged else "43.64",
                longitude=None if flagged else "-79.40" if index == 500 else "-79.38",
                observed_at=start + timedelta(seconds=index),
                speed_kmh=15,
            )
            item._prepare_original()
            records.append(item)
        VehicleLocationEvidence.objects.bulk_create(records)
        self.build_trips(vehicle_ids=[vehicle.pk])
        trip = saved_trips(self.case, vehicle_id=vehicle.pk).get()
        self.assertEqual(trip.source_count, 501)
        trip_url = self.live_server_url + reverse(
            "geo:trip_detail", args=(self.case.pk, trip.pk)
        )
        flagged_source = records[499]
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "geocode_locations",
            [{"kind": "vehicle-location", "id": str(flagged_source.pk)}],
            parameters={"reverse": False},
        )
        with patch.object(
            Geocoder,
            "lookup",
            return_value=[
                {
                    "latitude": 43.64,
                    "longitude": -79.38895,
                    "address": returned_address,
                    "granularity": "house",
                    "reference_id": "node:509",
                }
            ],
        ):
            process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        assessment = TripAddressAssessment.objects.create(
            case=self.case,
            lookup=run.result,
            finding_index=0,
            method_version=ADDRESS_METHOD_VERSION,
            outcome="flagged",
            reason="register_position_conflict",
            position=[43.64, -79.39],
            attribution="Synthetic reference",
            details={
                "original_address": flagged_source.address,
                "original_postal_code": "K1A 0A1",
                "candidate_address": returned_address,
                "candidate_postal_code": "K1A 0A2",
                "register_postal_code": "K1A 0A1",
                "register_position": [43.64, -79.39],
                "register_distance_m": 84.5,
                "register_reference": "20000000-0000-4000-8000-000000000002",
                "register_location_reference": "10000000-0000-4000-8000-000000000001",
                "register_release": "2026-06-26",
                "register_attribution": "Synthetic national address register release",
            },
        )
        TripAddressAssessmentSource.objects.create(
            case=self.case,
            assessment=assessment,
            observation=flagged_source,
            sha256=flagged_source.sha256,
        )
        review_url = reverse(
            "geo:trip_address_review", args=(self.case.pk, assessment.pk)
        )
        with sync_playwright() as playwright:
            for engine in self.engines():
                with (
                    self.subTest(engine=engine),
                    self.map_browser(playwright, engine) as browser,
                ):
                    self.in_database(
                        lambda: TripAddressAssessment.objects.filter(
                            pk=assessment.pk
                        ).update(reviewed_at=None, reviewed_by=None)
                    )
                    context = browser.new_context(
                        viewport={"width": 390, "height": 844}, reduced_motion="reduce"
                    )
                    self.authenticate(context)
                    self.mock_tiles(context, [])
                    page = context.new_page()
                    page.goto(trip_url)
                    marker = page.get_by_role(
                        "button", name="Flagged address estimate", exact=True
                    )
                    expect(marker).to_be_visible()
                    expect(page.locator("[data-case-map]")).to_have_attribute(
                        "data-trip-sources", "501"
                    )
                    expect(page.locator("[data-trip-legend]")).to_be_hidden()
                    expect(page.locator("[data-trip-status]")).to_contain_text(
                        "1 flagged estimate shown separately"
                    )
                    self.capture(page, engine, "trip-flagged-estimate")
                    map_element = page.get_by_role(
                        "region", name="Interactive trip map"
                    )
                    map_element.focus()
                    with page.expect_response(
                        lambda response: response.url.startswith(trip_url + "?cursor=0")
                    ):
                        page.keyboard.press("ArrowDown")
                    page.wait_for_function(
                        """() => {
                            const map = document.querySelector('#investigation-map');
                            const marker = map.querySelector('.case-map-flag');
                            const top = map.getBoundingClientRect().top;
                            return marker &&
                                marker.getBoundingClientRect().top - top < 120;
                        }"""
                    )
                    marker.press("Enter")
                    popup = page.locator(".leaflet-popup-content")
                    expect(popup).to_contain_text(
                        "The register and geocoder disagree on the address point."
                    )
                    page.wait_for_function(
                        """() => {
                            const map = document.querySelector('#investigation-map');
                            const popup = map.querySelector('.leaflet-popup-content');
                            const top = map.getBoundingClientRect().top;
                            return !map.classList.contains('leaflet-pan-anim') &&
                                popup && popup.getBoundingClientRect().top - top >= 100;
                        }"""
                    )
                    popup.get_by_role("link", name="Review address").press("Enter")
                    expect(
                        page.get_by_role("heading", name="Trip address check")
                    ).to_be_visible()
                    comparison = page.get_by_role("region", name="Address comparison")
                    for width, height in (
                        (1440, 900),
                        (1440, 1024),
                        (768, 1024),
                        (390, 844),
                        (320, 844),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        expect(comparison.get_by_text("43.64, -79.39")).to_be_visible()
                        expect(
                            comparison.get_by_text("Civic address", exact=True)
                        ).to_be_visible()
                        expect(
                            comparison.get_by_text("Building or access estimate")
                        ).to_be_visible()
                        expect(comparison.get_by_text("84.5 m")).to_be_visible()
                        expect(
                            comparison.get_by_text("Register location record")
                        ).to_be_visible()
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"), width
                        )
                        self.capture(page, engine, f"address-check-{width}x{height}")
                        page.emulate_media(color_scheme="dark")
                        self.capture(
                            page, engine, f"address-check-dark-{width}x{height}"
                        )
                        page.emulate_media(color_scheme="light")
                    page.evaluate("document.documentElement.style.fontSize = '200%'")
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 320
                    )
                    page.evaluate("document.documentElement.style.fontSize = ''")
                    page.emulate_media(color_scheme="dark")
                    self.capture(page, engine, "address-check-dark")
                    if engine == "chromium":
                        page.emulate_media(forced_colors="active")
                        self.capture(page, engine, "address-check-forced-colors")
                    page.emulate_media(color_scheme="light", forced_colors="none")
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.get_by_role("link", name="Back to trip", exact=True).press(
                        "Enter"
                    )
                    page.wait_for_url(
                        re.compile(
                            re.escape(trip_url)
                            + rf".*#trip-observation-{flagged_source.pk}$"
                        )
                    )
                    page.goto(
                        self.live_server_url
                        + reverse("core:analysis:processing", args=(self.case.pk,))
                        + "#review-heading"
                    )
                    review = page.locator(
                        f'#trip-address-reviews a[href="{review_url}"]'
                    )
                    expect(
                        page.get_by_role("heading", name="Needs review", exact=True)
                    ).to_be_visible()
                    review.press("Enter")
                    page.get_by_role("button", name="Mark reviewed", exact=True).press(
                        "Enter"
                    )
                    expect(
                        page.get_by_text("Marked reviewed by", exact=False)
                    ).to_be_visible()
                    page.get_by_role("link", name="Back to Processing").press("Enter")
                    expect(review).to_have_count(0)
                    page.goto(trip_url)
                    expect(marker).to_be_visible()
                    expect(page.locator("[data-trip-legend]")).to_be_hidden()
                    context.close()
                    fallback = browser.new_context(java_script_enabled=False)
                    self.authenticate(fallback)
                    fallback_page = fallback.new_page()
                    fallback_page.goto(self.live_server_url + review_url)
                    expect(
                        fallback_page.get_by_role("region", name="Address comparison")
                    ).to_contain_text("84.5 m")
                    expect(
                        fallback_page.get_by_role(
                            "link", name="Open original geocoder result"
                        )
                    ).to_be_visible()
                    fallback.close()
