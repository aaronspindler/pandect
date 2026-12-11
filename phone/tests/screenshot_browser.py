"""Exercise screenshot intake and held-message review without JavaScript."""

import re
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

from django.test import override_settings
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from core.analysis.tests.test_openai_gateway import OPENAI
from core.analysis.tests.testing import external_grant_kwargs
from core.models import AnalysisRun
from image.models import ImageEvidence
from people.models import Person
from phone.analysis.screenshot_messages import OPERATION
from phone.tests.test_screenshot_views import (
    OVERLAP_TEXT,
    process_example,
    selected_files,
)


@override_settings(PANDECT_AI_GATEWAY=OPENAI)
class ScreenshotImportBrowserTests(BrowserTestCase):
    artifact_subdirectory = "screenshot-import"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("screenshot-browser-owner")
        self.case = Case.objects.create(
            owner=self.owner, name="Synthetic screenshot case"
        )
        self.incoming = Person.objects.create(case=self.case, first_name="Contact")
        self.outgoing = Person.objects.create(case=self.case, first_name="Phone owner")
        external_grant_kwargs(self.case, OPERATION)

    def check_reflow(self, page):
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

    def test_review_screenshot_overlap_and_approve_ready_message(self):
        # The browser can request the review thumbnails and both overlap
        # previews together. Parser admission has its own tests.
        self.enterContext(patch("core.parsers.PREVIEW_SCOPE_WAITERS", 8))
        for attempt, engine in enumerate(self.engines):
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("core:evidence:bulk_create", case_id=self.case.pk))
                page.get_by_role("link", name="Import message screenshots").press(
                    "Enter"
                )
                page.get_by_label("Messaging app").select_option("snapchat")
                files = [
                    {"name": file.name, "mimeType": "image/png", "buffer": file.read()}
                    for file in selected_files()
                ]
                prepare = page.get_by_role("button", name="Prepare message review")
                page.get_by_label("Screenshots").set_input_files(files)
                prepare.press("Enter")
                if attempt:
                    expect(
                        page.get_by_label("Exact match for first.png")
                    ).to_be_visible()
                    self.check_reflow(page)
                    for file in files:
                        page.get_by_label(
                            f"Exact match for {file['name']}"
                        ).select_option("add")
                    page.get_by_label("Screenshots").set_input_files(files)
                    prepare.press("Enter")
                page.wait_for_url(
                    re.compile(r"/screenshots/[\da-f-]+/\?return_intake=$")
                )
                expect(
                    page.get_by_role("link", name="Back to Add evidence")
                ).to_be_visible()
                review_path = urlsplit(page.url).path
                run_id = UUID(review_path.rstrip("/").rsplit("/", 1)[-1])
                self.db(process_example, run_id)
                page.get_by_role("link", name="Refresh status").press("Enter")
                expect(page.get_by_text("Snapchat", exact=True)).to_be_visible()
                page.get_by_role("link", name="Processing", exact=True).first.press(
                    "Enter"
                )
                pending = page.get_by_role("region", name="Needs review", exact=True)
                review_link = pending.locator(f'a[href="{review_path}"]')
                expect(review_link).to_contain_text("Ready to review")
                for width in (1440, 390):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.capture(page, engine, f"processing-screenshot-review-{width}")
                review_link.press("Enter")
                expect(page.get_by_text("Snapchat", exact=True)).to_be_visible()
                page.get_by_role("button", name="Confirm screenshot order").press(
                    "Enter"
                )
                for label, person in (
                    ("Incoming messages", self.incoming),
                    ("Outgoing messages", self.outgoing),
                ):
                    page.get_by_role("group", name=label, exact=True).get_by_label(
                        "Person", exact=True
                    ).select_option(str(person.pk))
                page.get_by_label(
                    "I confirm these screenshots show one direct chat"
                ).check()
                page.get_by_role("button", name="Save participants").press("Enter")

                rows = page.get_by_role("region", name="Messages", exact=True)
                rows.get_by_role("link", name=OVERLAP_TEXT).first.press("Enter")
                compare = page.get_by_label(
                    "Compare with a message in the next screenshot"
                )
                expect(compare).to_be_visible()
                self.check_reflow(page)
                compare.select_option(index=1)
                page.get_by_role("button", name="Review possible overlap").press(
                    "Enter"
                )
                previews = page.get_by_alt_text("Possible overlap region in screenshot")
                expect(previews).to_have_count(2)
                for preview in previews.all():
                    expect(preview).to_have_js_property("complete", True)
                    expect(preview).not_to_have_js_property("naturalWidth", 0)
                for width in (1440, 390, 320):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    if width != 320:
                        self.capture(page, engine, f"overlap-review-{width}")
                page.get_by_label("These are the same message").check()
                page.get_by_role("button", name="Save overlap decision").press("Enter")

                rows.get_by_role("link", name=OVERLAP_TEXT).first.press("Enter")
                preview = page.get_by_alt_text("Message region in screenshot")
                expect(preview).to_have_js_property("complete", True)
                expect(preview).not_to_have_js_property("naturalWidth", 0)
                page.get_by_label("Basis for sent time").select_option("estimated_date")
                page.get_by_label("Estimated date").fill("2026-07-29")
                page.get_by_role("button", name="Save message review").press("Enter")
                page.get_by_role("button", name="Approve 1 ready message").press(
                    "Enter"
                )
                expect(
                    page.get_by_role("link", name="View conversation")
                ).to_be_visible()
                expect(
                    page.get_by_role("status").filter(has_text="1 to review")
                ).to_be_visible()

    def test_order_retained_screenshots_and_enter_review_without_javascript(self):
        first, second = [
            self.db(
                ImageEvidence.objects.create,
                case=self.case,
                uploaded_by=self.owner,
                title=title,
                file=file,
            )
            for title, file in zip(
                ("First retained screenshot", "Second retained screenshot"),
                selected_files(),
                strict=True,
            )
        ]
        self.enterContext(patch("core.parsers.PREVIEW_SCOPE_WAITERS", 8))
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(
                    self.url("phone:screenshot_import_retained", case_id=self.case.pk)
                    + f"?image={first.pk}"
                )
                self.check_reflow(page)
                page.get_by_role("button", name=f"Add {second.title}").press("Enter")
                page.get_by_role("button", name=f"Move {second.title} up").press(
                    "Enter"
                )
                selected = page.get_by_role("region", name="Selected screenshots (2/8)")
                expect(selected.get_by_role("link").first).to_have_text(second.title)
                page.get_by_label("Messaging app").select_option("messenger")
                page.get_by_role("button", name="Prepare message review").press("Enter")
                page.wait_for_url(re.compile(r"/screenshots/[\da-f-]+/$"))
                run_id = UUID(urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1])
                run = self.db(AnalysisRun.objects.get, pk=run_id)
                self.assertEqual(
                    [item["evidence_id"] for item in run.inputs],
                    [str(second.pk), str(first.pk)],
                )
                self.db(process_example, run_id)
                page.get_by_role("link", name="Refresh status").press("Enter")
                expect(
                    page.get_by_role("heading", name="Review message screenshots")
                ).to_be_visible()
                expect(
                    page.get_by_role("button", name="Confirm screenshot order")
                ).to_be_visible()
