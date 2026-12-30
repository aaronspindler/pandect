"""Publish two reported journeys without JavaScript, then retrace an exact cell."""

from django.core.files.uploadedfile import SimpleUploadedFile
from playwright.sync_api import expect

from cases.models import CaseMembership
from config.tests.browser_base import CaseBrowserTestCase
from document.models import DocumentEvidence
from document.tests.test_travel_manifest import MANIFEST
from people.models import Person


class ManifestBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "travel-manifest"

    def test_review_without_scripting_and_revisit_as_viewer(self):
        viewer = self.make_user("manifest-viewer")
        CaseMembership.objects.create(case=self.case, user=viewer)
        mara = Person.objects.create(case=self.case, first_name="Mara", last_name="Lee")
        Person.objects.create(case=self.case, first_name="Marah", last_name="Lee")
        for engine in self.engines:
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Ferry roster",
                file=SimpleUploadedFile("ferry.csv", MANIFEST),
            )
            url = self.url(
                "core:evidence:detail",
                case_id=self.case.pk,
                kind="document",
                evidence_id=document.pk,
            )
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page, self.owner)
                page.goto(url)
                self.open_evidence_panel(page, "more").get_by_role(
                    "link", name="Review travel manifest"
                ).press("Enter")
                expect(page.get_by_label("Decision for row 2")).to_have_value("include")
                expect(page.get_by_label("Decision for row 3")).to_have_value("include")
                expect(page.locator("#row-2-column-1")).to_contain_text("00087")
                self.capture(page, engine, "no-script")
                self.assert_viewport_reflow(page, engine, "review")
                page.get_by_label("Decision for row 2").select_option(str(mara.pk))
                page.get_by_role("link", name="Next row").first.press("Enter")
                expect(page.locator("#row-3")).to_be_in_viewport()
                page.get_by_text("Inspect source cells for row 3").press("Enter")
                expect(page.locator("#row-3-column-1")).to_contain_text("=2+2")
                page.get_by_role("link", name="Previous row").first.press("Enter")
                expect(page.get_by_label("Decision for row 2")).to_have_value(
                    str(mara.pk)
                )
                page.get_by_label("I checked the columns").check()
                page.get_by_role("button", name="Publish manifest").press("Enter")
                expect(page.get_by_text("2 published", exact=True)).to_be_visible()
                self.capture(page, engine, "published-mobile")
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, viewer)
                page.goto(url)
                page.get_by_role("link", name="View travel manifest").press("Enter")
                expect(page.get_by_text("No person linked", exact=True)).to_be_visible()
                expect(
                    page.get_by_role("button", name="Publish manifest")
                ).to_have_count(0)
                page.get_by_text("Inspect source cells for row 2").press("Enter")
                cell = page.locator("#row-2-column-6")
                expect(cell).to_contain_text("2026-07-06T01:15+05:30")
                expect(cell).to_contain_text("2026-07-05T19:45Z")
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    self.assert_viewport_reflow(page, engine, theme)
                page.emulate_media(forced_colors="active")
                self.capture(page, engine, "forced")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "large-text")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.get_by_role("link", name="Mara Lee", exact=True).press("Enter")
                page.get_by_role("link", name="Back to travel manifest").press("Enter")
                expect(page.locator("#row-2")).to_be_in_viewport()
