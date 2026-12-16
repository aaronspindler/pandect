"""Explicit Playwright journeys for vehicle import."""

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from playwright.sync_api import expect

from cases.models import CaseMembership
from config.tests.browser_base import CaseBrowserTestCase
from document.models import DocumentEvidence
from geo.models import (
    VehicleLocationEvidence,
    VehicleLocationImport,
)
from geo.tests.testing import csv_content, parse_csv, publish_locations
from geo.vehicle_import_jobs import enqueue_preparation, process_import
from vehicle.models import Vehicle


class VehicleImportBrowserTests(CaseBrowserTestCase):
    def test_device_association_dispute(self):
        van = Vehicle.objects.create(case=self.case, model="Van", license_plate="SAME")
        car = Vehicle.objects.create(case=self.case, model="Car", license_plate="SAME")
        first = publish_locations(van, self.owner, "first.csv")
        other = publish_locations(car, self.owner, "other.csv")
        url = (
            self.url(
                "geo:vehicle_import_review", case_id=self.case.pk, import_id=first.pk
            )
            + "?page=1&from=vehicles"
        )
        for engine in self.engines:
            for enhanced in (False, True):
                with (
                    self.subTest(engine=engine, enhanced=enhanced),
                    self.browser_page(engine, java_script_enabled=enhanced) as (
                        _,
                        page,
                    ),
                ):
                    self.authenticate(page)
                    page.goto(url)
                    compare = page.get_by_role("link", name="Compare Van and Car")
                    compare.focus()
                    expect(compare).to_be_focused()
                    self.assertGreaterEqual(compare.bounding_box()["height"], 44)
                    if not enhanced:
                        self.capture(page, engine, "device-assignments")
                        page.set_viewport_size({"width": 320, "height": 844})
                        self.capture(page, engine, "device-assignments-320")
                    compare.press("Enter")
                    expect(
                        page.get_by_role("heading", name="Device association dispute")
                    ).to_be_visible()
                    expect(page.get_by_role("heading", level=1)).to_have_count(1)
                    if not enhanced:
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
                            self.capture(
                                page, engine, f"device-dispute-{width}x{height}"
                            )
                        page.set_viewport_size({"width": 390, "height": 844})
                        page.evaluate(
                            "document.documentElement.style.fontSize = '200%'"
                        )
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"), 391
                        )
                        self.capture(page, engine, "device-dispute-large-text")
                        page.evaluate("document.documentElement.style.fontSize = ''")
                        page.set_viewport_size({"width": 1440, "height": 900})
                        page.evaluate("document.documentElement.style.zoom = '4'")
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            page.evaluate("document.documentElement.clientWidth") + 1,
                        )
                        self.capture(page, engine, "device-dispute-zoom")
                        page.evaluate("document.documentElement.style.zoom = ''")
                    page.get_by_role("link", name="Inspect 1 CSV row").first.press(
                        "Enter"
                    )
                    expect(page.locator("#source_rows")).to_be_focused()
                    page.locator(".import-observation summary").first.press("Enter")
                    expect(
                        page.get_by_role("link", name="Open observation")
                    ).to_be_visible()
                    expect(
                        page.get_by_text("Possible duplicate skipped", exact=False)
                    ).to_be_visible()
                    page.get_by_role("link", name="Back to decision").first.press(
                        "Enter"
                    )
                    expect(page.locator("#decision")).to_be_focused()
                    action = page.get_by_role("radio", name="Leave unresolved")
                    action.press("Space")
                    expect(action).to_be_checked()
                    self.assertNotEqual(
                        action.evaluate("el => getComputedStyle(el).outlineStyle"),
                        "none",
                    )
                    if not enhanced:
                        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                        self.capture(page, engine, "device-dispute-dark")
                        page.emulate_media(color_scheme="light", forced_colors="active")
                        self.capture(page, engine, "device-dispute-forced")
                        page.emulate_media(forced_colors="none")
                    page.keyboard.press(
                        "Alt+Tab"
                        if engine == "webkit" and sys.platform == "darwin"
                        else "Tab"
                    )
                    save = page.get_by_role("button", name="Save decision")
                    expect(save).to_be_focused()
                    save.press("Enter")
                    expect(
                        page.get_by_text("Device association review saved.", exact=True)
                    ).to_be_visible()
                    expect(page.get_by_text("Unresolved", exact=True)).to_be_visible()
                    page.get_by_role("link", name="Back to import", exact=True).press(
                        "Enter"
                    )
                    expect(page).to_have_url(url + f"#dispute-0-{other.pk}")
                    expect(compare).to_be_focused()

    def test_vehicle_location_csv_import_journey(self):
        vehicle = Vehicle.objects.create(case=self.case, model="Synthetic van")
        viewer = self.make_user("vehicle-import-viewer")
        CaseMembership.objects.create(case=self.case, user=viewer)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("vehicle:list", case_id=self.case.pk))
                page.get_by_role("link", name="Import vehicle locations").click()
                expect(
                    page.get_by_role("heading", name="Import vehicle locations")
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
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"vehicle-import-upload-{width}")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.get_by_label("Asset Location CSV").set_input_files(
                    {
                        "name": "synthetic-assets.csv",
                        "mimeType": "text/csv",
                        "buffer": csv_content(),
                    }
                )
                expect(page.get_by_label("Export timezone", exact=True)).to_have_value(
                    "America/Toronto"
                )
                page.get_by_label("Vehicle", exact=True).select_option(str(vehicle.pk))
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_label("Vehicle", exact=True).evaluate(
                    "element => element.scrollIntoView({block: 'center'})"
                )
                self.capture(page, engine, "vehicle-import-upload-controls-390")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.get_by_label("Source name or citation").fill(
                    "Synthetic tracking export"
                )
                page.get_by_label(
                    "Use Created Time as the reported observation time"
                ).check()
                page.get_by_role("button", name="Upload CSV").click()
                expect(
                    page.get_by_role("heading", name="Import vehicle locations")
                ).to_be_visible()
                expect(
                    page.get_by_role("heading", name="Preparing locations")
                ).to_be_visible()
                self.capture(page, engine, "vehicle-import-preparing")
                for width in (390, 320):
                    page.set_viewport_size({"width": width, "height": 844})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"vehicle-import-preparing-{width}")
                    page.locator("#processing-heading").evaluate(
                        "element => element.scrollIntoView({block: 'start'})"
                    )
                    self.capture(
                        page, engine, f"vehicle-import-preparing-progress-{width}"
                    )
                    page.evaluate("window.scrollTo(0, 0)")
                page.set_viewport_size({"width": 1440, "height": 900})
                import_id = urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1]

                def process_current_import(import_id=import_id):
                    batch = VehicleLocationImport.objects.get(pk=import_id)
                    return process_import(str(batch.pk), str(batch.job_token))

                self.db(process_current_import)
                refresh = page.get_by_role("link", name="Refresh status")
                refresh.focus()
                refresh.press("Enter")
                expect(page.locator("select[name=vehicle_0]")).to_have_value(
                    str(vehicle.pk)
                )
                add_from_review = page.get_by_role(
                    "button", name="Add a vehicle", exact=True
                )
                page.locator("select[name=vehicle_0]").select_option("")
                add_from_review.press("Enter")
                expect(page.get_by_role("heading", name="Add vehicle")).to_be_visible()
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(page.locator("select[name=vehicle_0]")).to_have_value("")
                add_from_review.press("Enter")
                page.get_by_label("Make", exact=True).fill(
                    f"Synthetic import van {engine}"
                )
                page.get_by_role("button", name="Add vehicle and return").press("Enter")
                expect(
                    page.get_by_role("heading", name="Choose the vehicles")
                ).to_be_visible()
                expect(page.locator("select[name=vehicle_0]")).to_have_value("")
                expect(page.locator("select[name=vehicle_0]")).to_contain_text(
                    f"Synthetic import van {engine}"
                )
                page.locator("select[name=vehicle_0]").select_option(str(vehicle.pk))
                preview = page.locator("summary").filter(
                    has_text=re.compile(r"^1 source row · Preview$")
                )
                expect(page.locator(".import-observation summary")).to_be_hidden()
                preview.press("Enter")
                page.locator(".import-observation summary").focus()
                page.locator(".import-observation summary").press("Enter")
                expect(
                    page.get_by_text("16 Sep 2026, 18:57:22 UTC", exact=True)
                ).to_be_visible()
                self.assertEqual(page.locator(".import-observation[open]").count(), 1)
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
                    self.capture(page, engine, f"vehicle-import-review-{width}")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "vehicle-import-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "vehicle-import-forced-colors")
                page.emulate_media(forced_colors="none")
                if page.locator("input[name=confirm_duplicates]").count():
                    page.get_by_label(
                        "Keep the possible duplicates as separate observations"
                    ).check()
                confirmation = page.get_by_label(
                    "Import these observations with the selected vehicle associations"
                )
                confirmation.focus()
                confirmation.press("Space")
                expect(confirmation).to_be_checked()
                page.get_by_role("button", name="Import locations", exact=True).focus()
                page.get_by_role("button", name="Import locations", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Importing observations")
                ).to_be_visible()
                self.capture(page, engine, "vehicle-import-publishing")
                page.set_viewport_size({"width": 390, "height": 844})
                self.capture(page, engine, "vehicle-import-publishing-390")
                page.set_viewport_size({"width": 1440, "height": 900})
                self.db(process_current_import)
                page.get_by_role("link", name="Refresh status").click()
                expect(
                    page.get_by_role("heading", name="Vehicle locations imported")
                ).to_be_visible()
                self.capture(page, engine, "vehicle-import-complete")
                expect(page.get_by_role("link", name="Open Trips")).to_have_attribute(
                    "href",
                    reverse(
                        "geo:case_map",
                        args=(self.case.pk,),
                        query={"vehicle_id": vehicle.pk},
                    ),
                )
                expect(page.get_by_role("link", name="View source CSV")).to_be_visible()
                expect(page.get_by_role("link", name="Refresh status")).to_have_count(0)
                page.set_viewport_size({"width": 390, "height": 844})
                self.capture(page, engine, "vehicle-import-complete-390")
                page.set_viewport_size({"width": 1440, "height": 900})
                expect(
                    page.get_by_role(
                        "heading", name="Imported observations", exact=True
                    )
                ).to_be_visible()
                page.locator(".import-results a").click()
                expect(
                    page.get_by_role("heading", name="Reported location")
                ).to_be_visible()
                expect(page.get_by_text("0.000 km/h", exact=True)).to_be_visible()
                receipt = page.get_by_text("Source receipt time", exact=True)
                expect(receipt).to_be_hidden()
                self.open_evidence_panel(page, "info")
                expect(
                    page.get_by_text("Original CSV row and interpretation", exact=True)
                ).to_be_visible()
                expect(receipt).to_be_visible()
                page.locator(".evidence-info > summary").press("Enter")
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
                    self.capture(
                        page, engine, f"vehicle-location-original-{width}x{height}"
                    )
                page.set_viewport_size({"width": 1440, "height": 900})
                page.emulate_media(color_scheme="dark")
                self.capture(page, engine, "vehicle-location-original-dark")
                page.emulate_media(color_scheme="light")
                with page.expect_download() as event:
                    page.get_by_role(
                        "link", name="Download original", exact=True
                    ).click()
                original = json.loads(Path(event.value.path()).read_bytes())
                self.assertEqual(original["schema"], "pandect.vehicle-location.v1")
                self.assertEqual(
                    original["raw_row"]["Serial Number"], "000000000000123"
                )
                detail_url = page.url
                with self.browser_page(engine, java_script_enabled=False) as (
                    _,
                    viewer_page,
                ):
                    self.sign_in(viewer_page, viewer)
                    viewer_page.goto(detail_url)
                    info = self.open_evidence_panel(viewer_page, "info")
                    expect(info.get_by_text("Your access", exact=True)).to_be_visible()
                    expect(info.get_by_text("Viewer", exact=True)).to_be_visible()
                    viewer_page.locator(".evidence-info > summary").press("Enter")
                    expect(
                        viewer_page.get_by_role("link", name="Edit details")
                    ).to_have_count(0)
                    expect(
                        viewer_page.get_by_role(
                            "link", name="Download original", exact=True
                        )
                    ).to_be_visible()
        self.assertEqual(
            self.db(VehicleLocationEvidence.objects.count), len(self.engines)
        )

    def test_vehicle_location_duplicates_can_be_skipped_or_kept(self):
        vehicle = Vehicle.objects.create(
            case=self.case, model="Synthetic duplicate van"
        )

        def prepare_duplicate_import(engine, keep):
            row = parse_csv(
                csv_content(**{"Asset": f"Synthetic {engine} {keep}"}), "UTC"
            )[0].raw
            original = csv_content(row, row)
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Synthetic duplicate CSV",
                file=SimpleUploadedFile("synthetic-duplicates.csv", original),
            )
            batch = VehicleLocationImport.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                document=document,
                timezone="UTC",
                selected_vehicle=vehicle,
            )
            enqueue_preparation(self.owner, self.case.pk, batch.pk)
            batch.refresh_from_db()
            process_import(str(batch.pk), str(batch.job_token))
            return batch.pk

        for engine in self.engines:
            for keep in (False, True):
                batch_id = self.db(prepare_duplicate_import, engine, keep)
                with (
                    self.subTest(engine=engine, keep=keep),
                    self.browser_page(engine, java_script_enabled=keep) as (_, page),
                ):
                    self.sign_in(page)
                    page.goto(
                        self.url(
                            "geo:vehicle_import_review",
                            case_id=self.case.pk,
                            import_id=batch_id,
                        )
                    )
                    choice = page.get_by_label(
                        "Keep the possible duplicates as separate observations"
                    )
                    expect(choice).not_to_be_checked()
                    self.assertFalse(choice.get_attribute("required"))
                    choice.focus()
                    expect(choice).to_be_focused()
                    self.assertNotEqual(
                        choice.evaluate("node => getComputedStyle(node).outlineStyle"),
                        "none",
                    )
                    if keep:
                        choice.press("Space")
                        expect(choice).to_be_checked()
                    page.get_by_role("button", name="Review possible duplicates").press(
                        "Enter"
                    )
                    page.get_by_role("button", name="Inspect earlier row").press(
                        "Enter"
                    )
                    expect(page.locator("#source-row-2")).to_be_in_viewport()
                    self.assertEqual(choice.is_checked(), keep)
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
                        choice.evaluate(
                            "node => node.scrollIntoView({block: 'center'})"
                        )
                        self.capture(page, engine, f"vehicle-duplicates-{keep}-{width}")
                    page.set_viewport_size({"width": 1440, "height": 900})
                    for appearance in ("dark", "light"):
                        page.emulate_media(
                            color_scheme=appearance, reduced_motion="reduce"
                        )
                        self.capture(
                            page, engine, f"vehicle-duplicates-{keep}-{appearance}"
                        )
                    page.emulate_media(forced_colors="active")
                    self.capture(
                        page, engine, f"vehicle-duplicates-{keep}-forced-colors"
                    )
                    page.emulate_media(forced_colors="none")
                    confirmation = page.get_by_label(
                        "Import these observations with the selected "
                        "vehicle associations"
                    )
                    confirmation.focus()
                    confirmation.press("Space")
                    page.get_by_role(
                        "button", name="Import locations", exact=True
                    ).focus()
                    page.get_by_role(
                        "button", name="Import locations", exact=True
                    ).press("Enter")
                    expect(
                        page.get_by_role("heading", name="Importing observations")
                    ).to_be_visible()

                    def publish(import_id=batch_id):
                        current = VehicleLocationImport.objects.get(pk=import_id)
                        return process_import(str(current.pk), str(current.job_token))

                    self.assertEqual(self.db(publish), "complete")
                    if keep:
                        page.evaluate(
                            "document.dispatchEvent(new Event('pandect:refresh'))"
                        )
                        expect(page.locator("[data-live-message]")).to_have_text(
                            "Vehicle locations imported"
                        )
                    else:
                        page.get_by_role("link", name="Refresh status").click()
                    expected = 2 if keep else 1
                    expect(page.locator(".import-results a")).to_have_count(expected)
                    expect(
                        page.get_by_text(f"{expected} observation", exact=False)
                    ).to_be_visible()
                    if not keep:
                        expect(
                            page.get_by_text(
                                "1 possible duplicate row skipped.", exact=False
                            )
                        ).to_be_visible()
                    self.capture(page, engine, f"vehicle-duplicates-{keep}-complete")
                    page.set_viewport_size({"width": 390, "height": 844})
                    self.capture(
                        page, engine, f"vehicle-duplicates-{keep}-complete-390"
                    )
