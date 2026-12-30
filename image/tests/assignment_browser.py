"""Walk from an image to both assignment accounts and back from the source row."""

from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from playwright.sync_api import expect

from cases.models import CaseMembership
from config.tests.browser_base import CaseBrowserTestCase
from core.analysis.errors import AnalysisError
from image.models import ImageEvidence
from image.tests.test_assignments import DAY, account_body
from image.tests.testing import jpeg_bytes
from text.models import TextEvidence


class AssignmentBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "assignment-review"

    def test_compare_and_cite_conflicting_assignment_rows(self):
        editor = self.make_user("reviewer")
        viewer = self.make_user("reader")
        for user, role in ((editor, "editor"), (viewer, "viewer")):
            CaseMembership.objects.create(case=self.case, user=user, role=role)
        for title, change in (("Dispatch roster", "18:00"), ("Handover log", "18:10")):
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=title,
                body=account_body(change),
            )
        for engine in self.engines:
            event = ImageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Depot camera",
                file=SimpleUploadedFile("depot.jpg", jpeg_bytes()),
            )
            start = self.url(
                "core:evidence:detail",
                case_id=self.case.pk,
                kind="image",
                evidence_id=event.pk,
            )
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page, editor)
                page.goto(start)
                self.open_evidence_panel(page, "more").get_by_role(
                    "link", name="Check assignments"
                ).press("Enter")
                page.get_by_role(
                    "link", name="Use as schedule · Dispatch roster"
                ).press("Enter")
                page.get_by_role("link", name="Use as report · Handover log").press(
                    "Enter"
                )
                expect(page.get_by_label("Resource as reported")).to_have_value("Van 7")
                page.get_by_label("Event start").fill(DAY + "18:03")
                for name in ("Image clock offset", "Schedule offset", "Report offset"):
                    page.get_by_label(name).fill("+00:00")
                page.get_by_role("button", name="Compare assignments").press("Enter")
                expect(page.get_by_text("Riley · Driver", exact=True)).to_be_visible()
                expect(page.get_by_text("Morgan · Driver", exact=True)).to_be_visible()
                page.get_by_role("button", name="Save review").press("Enter")
                expect(page.get_by_text("Current review", exact=True)).to_be_visible()
                saved = page.url
                self.capture(page, engine, "no-script")
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, viewer)
                page.goto(saved)
                self.assertEqual(
                    page.get_by_role("button", name="Save review").count(), 0
                )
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
                link = page.get_by_role("link", name="Line 2 of Dispatch roster")
                link.press("Enter")
                mark = page.locator("#cited-passage")
                expect(mark).to_contain_text("Morgan")
                page.get_by_role("link", name="Back to assignments").press("Enter")
                expect(link).to_be_focused()
                original = page.get_by_role("link", name="Depot camera", exact=True)
                original.press("Enter")
                page.get_by_role("link", name="Back to assignments").press("Enter")
                expect(original).to_be_focused()
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                page.goto(saved)
                page.get_by_role("link", name="Check these sources again").press(
                    "Enter"
                )
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role("button", name="Compare assignments").press("Enter")
                expect(page.locator(".error-summary").first).to_be_visible()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 391
                )
                self.capture(page, engine, "invalid")

    def test_unavailable_ambiguous_and_empty_assignment_reviews(self):
        for engine in self.engines:
            actor = self.make_user(f"assignment-{engine}")
            member = CaseMembership.objects.create(
                case=self.case, user=actor, role="editor"
            )
            event = ImageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Depot camera",
                file=SimpleUploadedFile("depot.jpg", jpeg_bytes()),
            )
            start = self.url(
                "core:evidence:assignments", case_id=self.case.pk, event_id=event.pk
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, actor)
                page.set_viewport_size({"width": 320, "height": 844})
                page.goto(start)
                if engine == self.engines[0]:
                    expect(
                        page.get_by_text("No active Text originals.", exact=False)
                    ).to_be_visible()
                    self.capture(page, engine, "empty")
                text = self.db(
                    TextEvidence.objects.create,
                    case=self.case,
                    uploaded_by=self.owner,
                    title="Duty record",
                    body="X" * 500,
                )
                report = self.db(
                    TextEvidence.objects.create,
                    case=self.case,
                    uploaded_by=self.owner,
                    title="Log",
                    body=account_body(),
                )
                choose = f"{start}?schedule={text.pk}&report={report.pk}"
                page.goto(choose)
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                page.get_by_label("Resource as reported").fill("Van 7")
                page.get_by_label("Event start").fill(DAY + "17:56")
                page.get_by_label("Event end, exclusive").fill(DAY + "18:03")
                for label in ("Image clock offset", "Schedule offset", "Report offset"):
                    page.get_by_label(label).fill("+00:00")
                page.locator("#id_schedule-1-use").select_option("unknown")
                for i in (1, 2):
                    page.locator(f"#id_report-{i}-use").select_option("assignment")
                page.get_by_role("button", name="Compare assignments").press("Enter")
                expect(
                    page.get_by_text("Incomplete account", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_text("No single assignment", exact=True)
                ).to_be_visible()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "window")
                with patch(
                    "image.assignment_views.verify_file_contents",
                    side_effect=AnalysisError("preview_busy"),
                ):
                    page.get_by_role("button", name="Save review").press("Enter")
                    expect(page.get_by_role("alert")).to_contain_text("busy")
                    expect(page.get_by_label("Event start")).to_have_value(
                        DAY + "17:56"
                    )
                    expect(
                        page.get_by_role("button", name="Save review")
                    ).to_have_count(0)
                    self.capture(page, engine, "busy")
                page.get_by_role("button", name="Compare assignments").press("Enter")
                expect(
                    page.get_by_text("No single assignment", exact=True)
                ).to_be_visible()
                self.db(member.delete)
                self.assertEqual(page.goto(choose).status, 404)
                expect(page.get_by_text("Riley", exact=False)).to_have_count(0)
