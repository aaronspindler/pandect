"""Create a cited gap and inspect the confirmed handoff without a provider."""

from django.test import override_settings
from playwright.sync_api import expect

from cases.models import CaseMembership, FollowUp
from cases.tests.test_follow_ups import email
from config.tests.browser_base import CaseBrowserTestCase


@override_settings(PANDECT_AIRGAP=True)
class FollowUpBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "follow-ups"

    def test_confirm_and_resolve_one_gap_from_two_replies(self):
        editor = self.make_user("case-editor")
        viewer = self.make_user("case-viewer")
        CaseMembership.objects.create(case=self.case, user=editor, role="editor")
        email(self.case, "north")
        email(self.case, "south")
        start = self.url("core:analysis:index", case_id=self.case.pk)
        for i, engine in enumerate(self.engines):
            question = f"Find the original gate instruction for shift {i + 1}"
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page, editor)
                page.goto(start)
                page.get_by_role("link", name="Follow-ups", exact=True).press("Enter")
                page.get_by_role("link", name="New follow-up").press("Enter")
                for name in ("north.eml", "south.eml"):
                    page.get_by_role("checkbox", name=name).check()
                page.get_by_role("button", name="Add selected sources").first.click()
                self.assert_viewport_reflow(page, engine, "choose")
                page.get_by_role("link", name="Review gap").press("Enter")
                page.get_by_label("What needs checking?").fill(question)
                page.get_by_label("Gap in the selected evidence").select_option(
                    "missing"
                )
                page.get_by_label("Assign to").select_option(label=self.owner.username)
                page.get_by_label("Due date").fill("2025-12-02")
                page.get_by_role("button", name="Create follow-up").click()
                expect(page.get_by_role("alert")).to_contain_text("required")
                expect(page.get_by_label("What needs checking?")).to_have_value(
                    question
                )
                self.capture(page, engine, "invalid")
                page.get_by_label("I reviewed the cited material").check()
                page.get_by_role("button", name="Create follow-up").press("Enter")
                expect(page.get_by_role("heading", name=question)).to_be_visible()
                detail = page.url
                page.get_by_role("link", name="north.eml").press("Enter")
                page.get_by_role("link", name="Back to follow-up", exact=True).press(
                    "Enter"
                )
                row = page.locator("li:target")
                expect(row).to_be_focused()
                expect(row).to_contain_text("north.eml")
                page.get_by_role("link", name="Back to follow-ups").press("Enter")
                page.get_by_role("link", name="Overdue", exact=True).press("Enter")
                expect(page.get_by_role("link", name=question)).to_be_visible()
                self.capture(page, engine, "overdue")
            if i == 0:
                email(self.case, "gate", reply=False)
            with (
                self.subTest(engine=engine, role="owner"),
                self.browser_page(engine, reduced_motion="reduce") as (_, page),
            ):
                self.authenticate(page)
                page.goto(detail)
                page.get_by_role("link", name="Resolve follow-up").press("Enter")
                page.get_by_role("link", name="Choose completion evidence").press(
                    "Enter"
                )
                page.get_by_role("checkbox", name="gate.eml").check()
                page.get_by_role("button", name="Add selected sources").first.click()
                page.get_by_role("link", name="Review resolution").press("Enter")
                expect(page.get_by_role("link", name="gate.eml")).to_be_visible()
                self.assert_viewport_reflow(page, engine, "resolve")
                page.get_by_label("I reviewed the evidence").check()
                page.get_by_role("button", name="Confirm resolution").press("Enter")
                expect(page.get_by_text("Change 2 · Resolved")).to_be_visible()
            membership = CaseMembership.objects.create(case=self.case, user=viewer)
            with (
                self.subTest(engine=engine, role="viewer"),
                self.browser_page(engine, reduced_motion="reduce") as (_, page),
            ):
                self.authenticate(page, viewer)
                page.goto(detail)
                expect(page.get_by_role("heading", name=question)).to_be_visible()
                expect(page.get_by_text("Change 2 · Resolved")).to_be_visible()
                expect(
                    page.get_by_role("button", name="Reopen follow-up")
                ).to_have_count(0)
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme)
                    self.assert_viewport_reflow(page, engine, theme)
                page.set_viewport_size({"width": 768, "height": 1024})
                page.evaluate("document.documentElement.style.fontSize='200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 769
                )
                page.emulate_media(forced_colors="active")
                page.get_by_role("link", name="gate.eml").focus()
                self.capture(page, engine, "zoom")
                page.get_by_role("link", name="gate.eml").press("Enter")
                page.get_by_role("link", name="Back to follow-up", exact=True).press(
                    "Enter"
                )
                expect(page.locator("#completion-1")).to_be_focused()
                self.db(membership.delete)
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_focused()
                expect(page.get_by_text(question, exact=True)).to_have_count(0)
                expect(page.get_by_role("link", name="gate.eml")).to_have_count(0)
                self.capture(page, engine, "revoked")
                self.assertEqual(page.goto(detail).status, 404)
        self.assertEqual(FollowUp.objects.count(), len(self.engines))
