"""Explicit Playwright journeys for location and vehicle."""

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from django.urls import reverse
from playwright.sync_api import expect

from cases.models import Case, CaseMembership
from config.tests.browser_artifacts import capture_png
from config.tests.browser_base import CaseBrowserTestCase
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.case_search.tests.fixtures import indexed
from geo.models import (
    LocationEvidence,
    PersonLocationEvidence,
    VehicleLocationEvidence,
)
from people.models import Person
from phone.models import TextMessageEvidence
from vehicle.models import Vehicle


class LocationAndVehicleBrowserTests(CaseBrowserTestCase):
    def test_person_return_restores_the_page_chosen_in_the_other_section(self):
        person = Person.objects.create(case=self.case, first_name="Riley")
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            sender=person,
            recipient=person,
            title="Reported contacts",
            body="\n".join(f"contact-{index}@example.test" for index in range(26)),
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "entities",
            [{"kind": "text-message", "id": str(message.pk)}],
        )
        process_run(run.pk)
        for index in range(25):
            PersonLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                person=person,
                title=f"Reported visit {index}",
                address=f"{index} Example Street",
            )
        profile = self.url("people:detail", case_id=self.case.pk, person_id=person.pk)
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(profile + "?q=Riley&page=3")
                page.get_by_role("link", name="Next evidence").press("Enter")
                expect(page.locator("#related-evidence")).to_be_focused()
                finding = page.locator(".analysis-finding-rows > li").first
                anchor = finding.get_attribute("id")
                finding.locator(".catalogue-title").press("Enter")
                back = page.get_by_role("link", name="Back to person", exact=True)
                back.press("Enter")
                second = profile + "?q=Riley&page=3&evidence_page=2"
                expect(page).to_have_url(second + "#" + anchor)
                expect(finding).to_be_focused()
                page.get_by_role("link", name="Next findings").press("Enter")
                expect(page.locator("#related-findings")).to_be_focused()
                evidence = page.locator(f"#evidence-text-message-{message.pk}")
                evidence.press("Enter")
                back.press("Enter")
                expect(page).to_have_url(
                    second + f"&findings_page=2#evidence-text-message-{message.pk}"
                )
                expect(evidence).to_be_focused()
                expect(evidence).to_be_in_viewport()

    def test_filtering_a_long_roster_keeps_the_chosen_person(self):
        Person.objects.bulk_create(
            Person(case=self.case, first_name=f"Contact {number}")
            for number in range(25)
        )
        chosen = Person.objects.create(case=self.case, first_name="Avery")
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(
                    self.url("core:evidence:create", case_id=self.case.pk)
                    + "?kind=person-location"
                )
                person = page.get_by_label("Person", exact=True)
                search = page.get_by_label("Filter choices for Person", exact=True)
                search.fill("avery")
                expect(person.locator("option")).to_have_count(2)
                expect(person).to_have_value("")
                search.press("Enter")
                expect(person).to_be_focused()
                person.select_option(str(chosen.pk))
                expect(search).to_have_value("")
                expect(person.locator("option")).to_have_count(27)
                search.fill("missing")
                expect(person).to_have_value(str(chosen.pk))
                expect(
                    page.get_by_text("0 matches. Your selection is unchanged.")
                ).to_be_visible()
                self.assertEqual(
                    person.evaluate(
                        "field => new FormData(field.form).get(field.name)"
                    ),
                    str(chosen.pk),
                )
                page.set_viewport_size({"width": 320, "height": 844})
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )

    def test_area_picker_updates_ordinary_form_fields(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(
                    self.url("core:analysis:create", case_id=self.case.pk)
                    + "?operation=proximity"
                )
                picker = page.locator("#area-picker")
                picker.locator("summary").press("Enter")
                expect(
                    page.locator("[data-area-map].leaflet-container")
                ).to_be_visible()
                centre = page.get_by_role("button", name="Use map centre")
                centre.press("Enter")
                expect(page.locator("#id_reference_latitude")).not_to_have_value("")
                expect(page.locator("#id_reference_longitude")).not_to_have_value("")
                page.get_by_label("Map action").select_option("vertex")
                centre.press("Enter")
                expect(page.locator("#id_polygon")).not_to_have_value("")
                page.get_by_role("button", name="Remove last point").press("Enter")
                expect(page.locator("#id_polygon")).to_have_value("")
                page.set_viewport_size({"width": 320, "height": 800})
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )

    def test_location_forms_explain_missing_case_records(self):
        other = Case.objects.create(owner=self.owner, name="Separate synthetic case")
        Person.objects.create(case=other, first_name="Foreign person")
        Vehicle.objects.create(case=other, make="Foreign vehicle")
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                for kind, field, action, message in (
                    (
                        "person-location",
                        "Person",
                        "Add person",
                        "Add a person to this case before recording a person location.",
                    ),
                    (
                        "vehicle-location",
                        "Vehicle",
                        "Add vehicle",
                        "Add a vehicle to this case before recording "
                        "a vehicle location.",
                    ),
                ):
                    with self.subTest(kind=kind):
                        page.goto(
                            self.url("core:evidence:create", case_id=self.case.pk)
                            + f"?kind={kind}"
                        )
                        expect(page.get_by_label(field, exact=True)).to_have_count(0)
                        expect(
                            page.get_by_role("button", name="Save location")
                        ).to_have_count(0)
                        self.capture(page, engine, f"missing-{kind}")
                        expect(page.get_by_text(message, exact=False)).to_be_visible()
                        link = page.get_by_role("link", name=action, exact=True)
                        expect(link).to_be_visible()
                        expect(link).to_have_attribute(
                            "href",
                            reverse(
                                "people:create"
                                if kind == "person-location"
                                else "vehicle:create",
                                args=[self.case.pk],
                                query={"kind": kind, "add_for": kind},
                            ),
                        )
                        link.click()
                        page.get_by_role("link", name="Cancel", exact=True).click()
                        expect(page.get_by_text(message, exact=False)).to_be_visible()

    def test_vehicle_workflow_responsive_keyboard_and_read_only_access(self):
        activity_url = self.url("cases:activity", case_id=self.case.pk)

        # Leaving a page mid-request can make WebKit report a cancelled case
        # access check as a script error. Let each check finish before moving on.
        def case_activity(request):
            return request.url == activity_url

        def follow(page, name):
            with page.expect_request_finished(case_activity):
                page.get_by_role("link", name=name, exact=True).press("Enter")

        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.set_viewport_size({"width": 390, "height": 844})
                with page.expect_request_finished(case_activity):
                    page.goto(self.url("cases:case_detail", case_id=self.case.pk))
                expect(page).to_have_url(
                    self.url("core:analysis:index", case_id=self.case.pk)
                )
                expect(
                    page.get_by_role("heading", name="Case overview", exact=True)
                ).to_be_visible()
                page.locator(".rail-menu > summary").press("Enter")
                vehicles = page.get_by_role(
                    "navigation", name="Case destinations"
                ).get_by_role("link", name="Vehicles", exact=True)
                vehicles.press("Enter")
                expect(
                    page.get_by_role("heading", name="Vehicles", exact=True)
                ).to_be_visible()
                page.set_viewport_size({"width": 1440, "height": 900})
                expect(
                    page.get_by_role("navigation", name="Investigation").get_by_role(
                        "link", name="Case overview", exact=True
                    )
                ).not_to_have_attribute("aria-current", re.compile(".+"))
                expect(vehicles).to_have_attribute("aria-current", "location")
                if engine == self.engines[0]:
                    expect(
                        page.get_by_role("heading", name="No vehicles yet")
                    ).to_be_visible()
                page.get_by_role("link", name="Add vehicle").first.focus()
                page.get_by_role("link", name="Add vehicle").first.press("Enter")
                expect(page.get_by_label("Notes", exact=True)).to_have_count(0)
                page.get_by_label("Color", exact=True).fill("Slate blue")
                page.get_by_role("button", name="Add vehicle", exact=True).click()
                expect(page.locator(".error-summary")).to_be_focused()
                expect(page.get_by_label("Color", exact=True)).to_have_value(
                    "Slate blue"
                )
                make = page.get_by_label("Make", exact=True)
                make.fill("Synthetic Motors")
                make.focus()
                make.press("Tab")
                expect(page.get_by_label("Model", exact=True)).to_be_focused()
                self.assertNotEqual(
                    page.get_by_label("Model", exact=True).evaluate(
                        "node => getComputedStyle(node).outlineStyle"
                    ),
                    "none",
                )
                page.get_by_label("Model", exact=True).fill(f"Hatchback {engine}")
                page.get_by_label("Year", exact=True).fill("2020")
                page.get_by_label("Color", exact=True).fill("Blue")
                page.get_by_label("License plate", exact=True).fill(f"SYN-{engine}")
                page.get_by_label("VIN", exact=True).fill("SYNTHETIC-PARTIAL")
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
                    self.capture(page, engine, f"vehicle-form-{width}-{height}")
                page.get_by_role("button", name="Add vehicle", exact=True).click()
                with page.expect_request_finished(case_activity):
                    page.get_by_role("link", name="Open vehicle").click()
                title = f"2020 Synthetic Motors Hatchback {engine}"
                expect(
                    page.get_by_role("heading", name=title, exact=True)
                ).to_be_visible()
                vehicle = self.db(
                    Vehicle.objects.get,
                    case=self.case,
                    license_plate=f"SYN-{engine}",
                )
                detail_url = page.url
                follow(page, "Jump to date")
                expect(page).to_have_url(
                    self.live_server_url
                    + reverse(
                        "geo:case_map",
                        args=(self.case.pk,),
                        query={"vehicle_id": vehicle.pk},
                        fragment="id_day",
                    )
                )
                expect(
                    page.get_by_role("heading", name="Trips", exact=True)
                ).to_be_visible()
                vehicle_filter = page.get_by_label("Vehicle", exact=True)
                expect(vehicle_filter).to_be_visible()
                expect(vehicle_filter).to_have_value(str(vehicle.pk))
                expect(
                    page.get_by_label(re.compile(r"^Jump to date \("))
                ).to_be_visible()
                with page.expect_request_finished(case_activity):
                    page.goto(detail_url)
                follow(page, "Import vehicle locations")
                expect(page.get_by_label("Vehicle", exact=True)).to_have_value(
                    str(vehicle.pk)
                )
                follow(page, "Cancel")
                expect(page).to_have_url(detail_url)
                follow(page, "Add a location")
                expect(page.get_by_label("Vehicle", exact=True)).to_have_value(
                    str(vehicle.pk)
                )
                self.capture(page, engine, "vehicle-location-preselected")
                observation = self.db(
                    VehicleLocationEvidence.objects.create,
                    case=self.case,
                    uploaded_by=self.owner,
                    vehicle=vehicle,
                    title="Synthetic vehicle observation",
                    address="10 Example Street",
                    observed_at=datetime(2026, 9, 16, 18, 57, 22, tzinfo=UTC),
                )
                page.goto(detail_url)
                expect(
                    page.get_by_text("Latest dated observation", exact=False)
                ).to_be_visible()
                # The new observation starts trip preparation and a second check.
                expect(page.locator("#vehicle-trips")).to_have_attribute(
                    "data-live-poll", "true"
                )
                observation_url = reverse(
                    "core:evidence:detail",
                    args=[self.case.pk, "vehicle-location", observation.pk],
                )
                latest = page.get_by_role("link", name="10 Example Street", exact=True)
                expect(latest).to_have_attribute(
                    "href",
                    re.compile(rf"^{re.escape(observation_url)}\?source_return="),
                )
                with page.expect_request_finished(case_activity):
                    latest.press("Enter")
                follow(page, "Back to vehicle")
                expect(page).to_have_url(detail_url + "#locations-heading")
                expect(page.locator("#locations-heading")).to_be_focused()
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
                    self.capture(page, engine, f"vehicle-detail-{width}-{height}")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "vehicle-detail-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "vehicle-detail-forced-colors")
                    page.emulate_media(forced_colors="none")
                page.emulate_media(color_scheme="light")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 1441
                )
                self.capture(page, engine, "vehicle-detail-200-percent-text")
                page.evaluate("document.documentElement.style.fontSize = ''")
                self.db(
                    self.enterContext,
                    indexed(self.case, [("record", "vehicle", vehicle.pk)]),
                )
                with page.expect_request_finished(case_activity):
                    page.get_by_role("link", name="Back to vehicles").click()
                page.get_by_role("searchbox", name="Search vehicles").fill(
                    "no matching vehicle"
                )
                with page.expect_request_finished(case_activity):
                    page.get_by_role("button", name="Search", exact=True).click()
                expect(
                    page.get_by_role("heading", name="No matching vehicles")
                ).to_be_visible()
                with page.expect_request_finished(case_activity):
                    page.get_by_role("link", name="Clear filters").first.click()
                for width, height in ((1440, 900), (390, 844), (320, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    expect(
                        page.get_by_role("link", name=title, exact=True).locator(
                            ".collection-row-meta"
                        )
                    ).to_contain_text(f"License plate: SYN-{engine}")
                    self.capture(page, engine, f"vehicle-list-{width}-{height}")
                page.get_by_role("link", name=title, exact=True).click()
                page.get_by_role("link", name="Edit vehicle").click()
                page.get_by_label("Color", exact=True).fill("Slate blue")
                self.db(
                    Vehicle.objects.filter(
                        case=self.case, license_plate=f"SYN-{engine}"
                    ).update,
                    color="A newer color",
                    updated_at=self.case.updated_at,
                )
                page.get_by_role("button", name="Save changes", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Review the latest saved details")
                ).to_be_visible()
                expect(page.get_by_label("Color", exact=True)).to_have_value(
                    "Slate blue"
                )
                page.get_by_role("button", name="Save reviewed changes").click()
                expect(page.get_by_text("Slate blue", exact=True)).to_be_visible()

            viewer = self.make_user(f"vehicle-viewer-{engine}")
            CaseMembership.objects.create(case=self.case, user=viewer)
            # Verify ordinary links/forms without JavaScript for a read-only role.
            with self.browser_page(engine, java_script_enabled=False) as (_, page):
                self.sign_in(page, viewer)
                page.goto(self.url("vehicle:list", case_id=self.case.pk))
                expect(page.get_by_role("link", name="Add vehicle")).to_have_count(0)
                page.get_by_role("link", name=title, exact=True).click()
                expect(
                    page.get_by_text("Viewer · Read only", exact=True)
                ).to_be_visible()
                expect(page.get_by_role("link", name="Edit vehicle")).to_have_count(0)
                expect(page.get_by_role("link", name="Delete vehicle")).to_have_count(0)

            # Owner-only deletion also works without JavaScript and needs confirmation.
            with self.browser_page(engine, java_script_enabled=False) as (_, page):
                self.sign_in(page)
                page.goto(self.url("vehicle:list", case_id=self.case.pk))
                page.get_by_role("link", name="Add vehicle").first.click()
                page.get_by_label("License plate", exact=True).fill(f"DELETE-{engine}")
                page.get_by_role("button", name="Add vehicle", exact=True).click()
                expect(
                    page.get_by_role("link", name="Delete vehicle", exact=True)
                ).to_be_visible()
                page.get_by_role(
                    "link", name="Delete vehicle"
                ).scroll_into_view_if_needed()
                self.capture(page, engine, "vehicle-delete-entry")
                page.get_by_role("link", name="Delete vehicle").click()
                expect(
                    page.get_by_role("heading", name=f"Delete DELETE-{engine}?")
                ).to_be_visible()
                page.get_by_role(
                    "checkbox",
                    name="I understand this permanently deletes this vehicle record.",
                    exact=True,
                ).check()
                page.get_by_role("button", name="Permanently delete vehicle").click()
                expect(
                    page.get_by_role("heading", name="Vehicles", exact=True)
                ).to_be_visible()
                self.assertFalse(
                    self.db(
                        Vehicle.objects.filter(license_plate=f"DELETE-{engine}").exists
                    )
                )

    def test_location_and_person_location_journey(self):
        person = Person.objects.create(case=self.case, first_name="Alex Example")
        for engine in self.engines:
            for kind, model in (
                ("location", LocationEvidence),
                ("person-location", PersonLocationEvidence),
            ):
                with (
                    self.subTest(engine=engine, kind=kind),
                    self.browser_page(engine, java_script_enabled=False) as (_, page),
                ):
                    self.sign_in(page)
                    page.goto(
                        self.url("core:evidence:create", case_id=self.case.pk)
                        + f"?kind={kind}"
                    )
                    page.locator("[data-additional-evidence-details] > summary").focus()
                    page.locator("[data-additional-evidence-details] > summary").press(
                        "Enter"
                    )
                    source = page.get_by_label("Source", exact=True)
                    source.focus()
                    expect(source).to_be_focused()
                    self.assertNotEqual(
                        source.evaluate("node => getComputedStyle(node).outlineStyle"),
                        "none",
                    )
                    page.locator("h1").scroll_into_view_if_needed()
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
                        capture_png(
                            page,
                            path=str(
                                self.artifacts
                                / f"{engine}-{kind}-form-{width}x{height}.png"
                            ),
                            full_page=True,
                        )
                    title = f"Synthetic {kind} {engine}"
                    page.get_by_label("Title", exact=True).fill(title)
                    source.fill("Synthetic harbour witness")
                    if kind == "person-location":
                        page.get_by_label("Person", exact=True).select_option(
                            str(person.pk)
                        )
                    page.get_by_role("button", name="Save location").click()
                    expect(page.locator("#id_title")).to_have_value(title)
                    expect(page.locator("#id_source")).to_have_value(
                        "Synthetic harbour witness"
                    )
                    expect(page.locator(".error-summary")).to_be_visible()
                    page.get_by_label("Address", exact=True).fill(
                        "Synthetic harbour office"
                    )
                    page.get_by_label("Latitude", exact=True).fill("0")
                    page.get_by_label("Longitude", exact=True).fill("-79.123456")
                    page.get_by_label("Observed at (UTC)", exact=True).fill(
                        "2026-01-02T03:04"
                    )
                    page.get_by_role("button", name="Save location").click()
                    expect(
                        page.get_by_role("heading", name=title, exact=True)
                    ).to_be_visible()
                    expect(
                        page.get_by_role("heading", name="Reported location")
                    ).to_be_visible()
                    record = self.db(model.objects.get, case=self.case, title=title)
                    self.assertEqual(record.source, "Synthetic harbour witness")
                    for width, height in ((1440, 900), (390, 844), (320, 844)):
                        page.set_viewport_size({"width": width, "height": height})
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            width + 1,
                        )
                        self.capture(page, engine, f"{kind}-original-{width}x{height}")
                    with page.expect_download() as event:
                        page.get_by_role(
                            "link", name="Download original", exact=True
                        ).click()
                    content = Path(event.value.path()).read_bytes()
                    self.assertEqual(
                        event.value.suggested_filename, f"evidence-{record.pk}.json"
                    )
                    self.assertEqual(hashlib.sha256(content).hexdigest(), record.sha256)
                    self.assertEqual(json.loads(content)["latitude"], "0.000000")
                    page.get_by_role("link", name="Edit details", exact=True).click()
                    expect(page.locator("#id_address")).to_have_count(0)
                    updated_source = "Updated synthetic source"
                    page.get_by_label("Source", exact=True).fill(updated_source)
                    page.get_by_role("button", name="Save changes", exact=True).click()
                    expect(page.get_by_text(updated_source, exact=True)).to_be_visible()
                    self.db(record.refresh_from_db)
                    self.assertEqual(record.source, updated_source)
                    self.assertEqual(hashlib.sha256(content).hexdigest(), record.sha256)
                    if kind == "person-location":
                        profile = self.url(
                            "people:detail", case_id=self.case.pk, person_id=person.pk
                        )
                        page.goto(profile + "?q=Alex&page=1")
                        row = f"#evidence-person-location-{record.pk}"
                        page.locator(row).press("Enter")
                        page.get_by_role(
                            "link", name="Back to person", exact=True
                        ).press("Enter")
                        expect(page).to_have_url(profile + "?q=Alex&page=1" + row)
                        expect(page.locator(row)).to_be_in_viewport()
