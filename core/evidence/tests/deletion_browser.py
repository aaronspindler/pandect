"""Explicit Playwright journeys for evidence deletion."""

import json
import sys
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from config.tests.browser_base import CaseBrowserTestCase
from document.models import DocumentEvidence
from geo.models import (
    VehicleLocationEvidence,
    VehicleLocationImport,
)
from geo.tests.testing import csv_content, parse_csv
from vehicle.models import Vehicle


class EvidenceDeletionBrowserTests(CaseBrowserTestCase):
    def test_superuser_evidence_deletion(self):
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save(update_fields=["is_staff", "is_superuser"])
        for engine in self.engines:
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Synthetic original {engine}",
                file=SimpleUploadedFile("original.txt", b"Synthetic original"),
            )
            change_url = self.live_server_url + reverse(
                "admin:document_documentevidence_change", args=[document.pk]
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(change_url)
                page.get_by_role("button", name="Delete", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Delete", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_text("This permanently deletes", exact=False)
                ).to_be_visible()
                confirm = page.get_by_role("button", name="Permanently delete evidence")
                confirm.focus()
                expect(confirm).to_be_focused()
                confirm.press(
                    "Alt+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Tab"
                )
                expect(page.get_by_role("button", name="Cancel")).to_be_focused()
                page.get_by_role("button", name="Cancel").press("Enter")
                expect(page).to_have_url(change_url)
                self.assertTrue(
                    self.db(DocumentEvidence.objects.filter(pk=document.pk).exists)
                )
                page.get_by_role("button", name="Delete", exact=True).click()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    expect(confirm).to_be_visible()
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"evidence-delete-{width}-{height}")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "evidence-delete-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    confirm.focus()
                    expect(confirm).to_be_focused()
                    self.capture(page, engine, "evidence-delete-forced-colors")
            with self.browser_page(engine, java_script_enabled=False) as (_, page):
                self.sign_in(page)
                page.goto(change_url)
                page.get_by_role("button", name="Delete", exact=True).click()
                page.get_by_role("button", name="Cancel").click()
                expect(page).to_have_url(change_url)
                page.get_by_role("button", name="Delete", exact=True).click()
                page.get_by_role("button", name="Permanently delete evidence").press(
                    "Enter"
                )
                expect(
                    page.get_by_role(
                        "heading", name="Select document evidence to change"
                    )
                ).to_be_visible()
                self.assertFalse(
                    self.db(DocumentEvidence.objects.filter(pk=document.pk).exists)
                )
                self.assertFalse(document.file.storage.exists(document.file.name))

    def test_in_app_superuser_evidence_deletion(self):
        self.owner.is_superuser = True
        self.owner.save(update_fields=["is_superuser"])
        for engine in self.engines:
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Synthetic deletion {engine}",
                file=SimpleUploadedFile("original.txt", b"Synthetic original"),
            )
            source = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Retained import {engine}",
                file=SimpleUploadedFile("source.csv", b"Synthetic retained CSV"),
            )
            VehicleLocationImport.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                document=source,
                timezone="UTC",
            )
            detail_url = self.url(
                "core:evidence:detail",
                case_id=self.case.pk,
                kind="document",
                evidence_id=document.pk,
            )
            suffix = "?q=Synthetic&type=document&state=all&page=1"
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(detail_url + suffix)
                self.open_evidence_panel(page, "more")
                delete_link = page.get_by_role(
                    "link", name="Delete evidence", exact=True
                )
                delete_link.focus()
                expect(delete_link).to_be_focused()
                self.assertNotEqual(
                    delete_link.evaluate("node => getComputedStyle(node).outlineStyle"),
                    "none",
                )
                self.capture(page, engine, "product-evidence-delete-details-desktop")
                self.open_evidence_panel(page, "more")
                delete_link.click()
                expect(
                    page.get_by_role("heading", name=f"Delete {document.title}?")
                ).to_be_visible()
                self.assertTrue(
                    self.db(DocumentEvidence.objects.filter(pk=document.pk).exists)
                )
                check = page.get_by_role("checkbox")
                check.focus()
                check.press("Space")
                expect(check).to_be_checked()
                check.press(
                    "Alt+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Tab"
                )
                expect(
                    page.get_by_role("link", name="Cancel", exact=True)
                ).to_be_focused()
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(page).to_have_url(
                    detail_url + suffix + "&info=1#evidence-details-heading"
                )
                self.open_evidence_panel(page, "more")
                delete_link.click()
                confirm = page.get_by_role("button", name="Permanently delete evidence")
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    expect(confirm).to_be_visible()
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.assertGreaterEqual(confirm.bounding_box()["height"], 44)
                    self.capture(
                        page, engine, f"product-evidence-delete-{width}-{height}"
                    )
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "product-evidence-delete-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    confirm.focus()
                    expect(confirm).to_be_focused()
                    self.capture(page, engine, "product-evidence-delete-forced-colors")
                    page.emulate_media(forced_colors="none")
                page.emulate_media(color_scheme="light")
                page.goto(
                    self.url(
                        "core:evidence:detail",
                        case_id=self.case.pk,
                        kind="document",
                        evidence_id=source.pk,
                    )
                    + "?section=details"
                )
                self.open_evidence_panel(page, "more")
                page.get_by_role("link", name="Delete evidence", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Exactly what will be removed")
                ).to_be_visible()
                expect(confirm).to_be_visible()
                self.capture(page, engine, "product-evidence-delete-import-source")
                page.get_by_role("link", name="Cancel", exact=True).click()
                expect(
                    page.get_by_role("heading", name=source.title, exact=True)
                ).to_be_visible()
            with self.browser_page(engine, java_script_enabled=False) as (_, page):
                self.sign_in(page)
                page.goto(detail_url + suffix + "&info=1#evidence-details-heading")
                page.set_viewport_size({"width": 390, "height": 844})
                delete_link = page.get_by_role(
                    "link", name="Delete evidence", exact=True
                )
                self.open_evidence_panel(page, "more")
                delete_link.focus()
                self.capture(page, engine, "product-evidence-delete-details-mobile")
                delete_link.press("Enter")
                page.get_by_role("link", name="Cancel", exact=True).click()
                expect(page).to_have_url(
                    detail_url + suffix + "&info=1#evidence-details-heading"
                )
                self.open_evidence_panel(page, "more")
                delete_link.click()
                page.get_by_role("checkbox").check()
                page.get_by_role("button", name="Permanently delete evidence").press(
                    "Enter"
                )
                expect(page).to_have_url(
                    self.url("core:evidence:list", case_id=self.case.pk) + suffix
                )
                expect(
                    page.get_by_text("Evidence deleted.", exact=True)
                ).to_be_visible()
                self.assertFalse(
                    self.db(DocumentEvidence.objects.filter(pk=document.pk).exists)
                )
                self.assertFalse(document.file.storage.exists(document.file.name))

    def test_imported_source_deletion_inventory(self):

        from core.models import AnalysisArtifact, AnalysisResult, AnalysisRun
        from geo.models import VehicleLocationImportRow

        self.owner.is_superuser = True
        self.owner.save(update_fields=["is_superuser"])
        for engine in self.engines:
            vehicle = Vehicle.objects.create(
                case=self.case, model=f"Retained van {engine}"
            )
            row = parse_csv(csv_content(), "UTC")[0]
            source = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Imported source {engine}",
                file=SimpleUploadedFile(
                    "imported-source.csv", csv_content(*[row.raw for _ in range(55)])
                ),
            )
            batch = VehicleLocationImport.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                document=source,
                timezone="UTC",
                status="complete",
                completed_at=timezone.now(),
                row_count=55,
            )
            observations = []
            for index in range(55):
                observations.append(
                    VehicleLocationEvidence.objects.create(
                        case=self.case,
                        uploaded_by=self.owner,
                        vehicle=vehicle,
                        title=f"Imported position {index + 1}",
                        import_batch=batch,
                        source_row=index + 2,
                        raw_row=row.raw,
                        **row.values,
                    )
                )
            VehicleLocationImportRow.objects.bulk_create(
                [
                    VehicleLocationImportRow(
                        batch=batch,
                        number=index + 2,
                        group_index=0,
                        raw=row.raw,
                        fingerprint=row.fingerprint,
                    )
                    for index in range(55)
                ]
            )
            source_id = str(observations[0].pk)
            run = AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.owner,
                operation="location_quality",
                method_version="1",
                status="complete",
                inputs=[
                    {
                        "id": source_id,
                        "kind": "vehicle-location",
                        "evidence_id": source_id,
                    }
                ],
            )
            result = AnalysisResult.objects.create(case=self.case, run=run)
            artifact = AnalysisArtifact.objects.create(
                case=self.case,
                result=result,
                source_id=source_id,
                file=SimpleUploadedFile("preview.jpg", b"Synthetic derived image"),
                sha256="a" * 64,
                width=1,
                height=1,
            )
            url = self.url(
                "core:evidence:detail",
                case_id=self.case.pk,
                kind="document",
                evidence_id=source.pk,
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(url + "?section=details")
                self.open_evidence_panel(page, "more")
                page.get_by_role("link", name="Delete evidence", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Exactly what will be removed")
                ).to_be_visible()
                expect(
                    page.get_by_text("imported-source.csv", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_text("Generated image preview", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_text("115 records and 2 stored files.", exact=True)
                ).to_be_visible()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("window.scrollTo(0, 0)")
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(
                        page, engine, f"source-deletion-inventory-{width}-{height}"
                    )
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "source-deletion-inventory-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(
                        page, engine, "source-deletion-inventory-forced-colors"
                    )
                    page.emulate_media(forced_colors="none")
                page.emulate_media(color_scheme="light")
                page.evaluate("window.originalReviewDocument = true")
                page.get_by_role("link", name="Next inventory page").click()
                expect(
                    page.get_by_role("navigation", name="Deletion inventory pages")
                ).to_contain_text("Page 2 of 3")
                self.assertFalse(
                    page.evaluate("Boolean(window.originalReviewDocument)")
                )
                with page.expect_download() as event:
                    page.get_by_role(
                        "link", name="Download the complete deletion inventory (JSON)"
                    ).click()
                self.assertEqual(
                    event.value.suggested_filename, f"deletion-{source.pk}.json"
                )
                inventory = json.loads(Path(event.value.path()).read_bytes())
                self.assertEqual(len(inventory["entries"]), 117)
                self.assertTrue(
                    {str(obs.pk) for obs in observations}
                    <= {entry["id"] for entry in inventory["entries"]}
                )
                check = page.get_by_role("checkbox")
                check.focus()
                check.press("Space")
                check.press(
                    "Alt+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Tab"
                )
                expect(
                    page.get_by_role("link", name="Cancel", exact=True)
                ).to_be_focused()
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(page).to_have_url(url + "?info=1#evidence-details-heading")
                self.open_evidence_panel(page, "more")
                page.get_by_role("link", name="Delete evidence", exact=True).click()

                def add_late_observation(vehicle=vehicle, batch=batch):
                    return VehicleLocationEvidence.objects.create(
                        case=self.case,
                        uploaded_by=self.owner,
                        vehicle=vehicle,
                        title="Imported after review",
                        import_batch=batch,
                        source_row=100,
                        address="Synthetic late observation",
                    ).pk

                late_id = self.db(add_late_observation)
                page.get_by_role("checkbox").check()
                page.get_by_role("button", name="Permanently delete evidence").click()
                expect(
                    page.get_by_text("What will be removed has changed", exact=False)
                ).to_be_visible()
                expect(page.get_by_role("checkbox")).not_to_be_checked()
                self.assertTrue(
                    self.db(DocumentEvidence.objects.filter(pk=source.pk).exists)
                )
                self.capture(page, engine, "source-deletion-inventory-refreshed")
            with self.browser_page(engine, java_script_enabled=False) as (_, page):
                self.sign_in(page)
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(url + "?section=details")
                self.open_evidence_panel(page, "more")
                page.get_by_role("link", name="Delete evidence", exact=True).click()
                page.get_by_role("link", name="Next inventory page").click()
                page.get_by_role("checkbox").check()
                page.get_by_role("button", name="Permanently delete evidence").press(
                    "Enter"
                )
                expect(
                    page.get_by_text("Evidence deleted.", exact=True)
                ).to_be_visible()
                for model, identifier in (
                    (DocumentEvidence, source.pk),
                    (VehicleLocationImport, batch.pk),
                    (AnalysisRun, run.pk),
                    (AnalysisArtifact, artifact.pk),
                    (VehicleLocationEvidence, late_id),
                ):
                    self.assertFalse(
                        self.db(model.objects.filter(pk=identifier).exists)
                    )
                self.assertFalse(
                    self.db(
                        VehicleLocationEvidence.objects.filter(
                            import_batch_id=batch.pk
                        ).exists
                    )
                )
                self.assertFalse(
                    self.db(
                        VehicleLocationImportRow.objects.filter(
                            batch_id=batch.pk
                        ).exists
                    )
                )
                self.assertTrue(self.db(Vehicle.objects.filter(pk=vehicle.pk).exists))
                for original in (source.file, artifact.file):
                    self.assertFalse(original.storage.exists(original.name))
