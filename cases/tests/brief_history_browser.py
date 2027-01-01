"""Review one clock interpretation, inspect a disagreement and return."""

from django.test import override_settings
from playwright.sync_api import expect

from cases.models import BriefRevision, CaseMembership
from cases.tests.test_brief_history import gate_reviews
from config.tests.browser_base import CaseBrowserTestCase


@override_settings(PANDECT_AIRGAP=True)
class BriefHistoryBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "brief-history"

    def test_owner_checks_a_new_log_before_issuing_a_replacement(self):
        first, second, _, _, log = gate_reviews(self.case, self.owner)
        BriefRevision.objects.filter(pk=second.pk).update(
            reviewed_at=None, reviewed_by=None
        )
        start = (
            self.url("cases:briefs", case_id=self.case.pk)
            + f"?kind=document&original={log.pk}"
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page)
                page.goto(start)
                self.assert_viewport_reflow(page, engine, "picker")
                page.get_by_role("link", name="Compare without saving").press("Enter")
                expect(page.get_by_text(first.conclusion, exact=True)).to_be_visible()
                original = page.get_by_role("link", name="Late delivery")
                page.get_by_role("link", name="Jump to selected originals").press(
                    "Enter"
                )
                expect(page.locator("#selected")).to_be_focused()
                expect(original).to_be_in_viewport()
                self.capture(page, engine, "new-log")
                original.press("Enter")
                page.get_by_role("link", name="Back to review").press("Enter")
                expect(page.locator("#selected-1")).to_be_focused()
                expect(original).to_be_in_viewport()
                page.get_by_role("link", name="Show earlier review only").press("Enter")
                expect(
                    page.get_by_role("heading", name="Reconstruct review")
                ).to_be_visible()
                expect(original).to_have_count(0)
                self.assertEqual(
                    self.db(
                        BriefRevision.objects.filter(reviewed_at__isnull=False).count
                    ),
                    1,
                )

    def test_viewer_reopens_the_review_and_compares_issued_citations(self):
        viewer = self.make_user("observer")
        CaseMembership.objects.create(case=self.case, user=viewer)
        first, later, _, _, _ = gate_reviews(self.case, self.owner)
        url = self.url(
            "cases:brief_revision", case_id=self.case.pk, revision_id=first.pk
        )
        for engine in self.engines:
            for scripts in (True, False):
                with (
                    self.subTest(engine=engine, scripts=scripts),
                    self.browser_page(
                        engine,
                        java_script_enabled=scripts,
                        reduced_motion="reduce",
                        timezone_id="Pacific/Auckland",
                    ) as (_, page),
                ):
                    self.authenticate(page, viewer)
                    page.goto(url)
                    page.get_by_role("link", name="Reconstruct review").press("Enter")
                    expect(
                        page.get_by_role("heading", name="Reconstruct review")
                    ).to_be_visible()
                    expect(
                        page.get_by_text(first.conclusion, exact=True)
                    ).to_be_visible()
                    expect(page.get_by_text("18:10")).to_have_count(0)
                    expect(page.get_by_role("search")).to_have_count(0)
                    compare = page.get_by_role(
                        "link", name="Compare with current evidence"
                    )
                    compare.focus()
                    expect(compare).to_be_focused()
                    if scripts:
                        self.assert_viewport_reflow(page, engine, "earlier")
                    compare.press("Enter")
                    expect(
                        page.get_by_role(
                            "heading", name="Compare with current evidence"
                        )
                    ).to_be_visible()
                    expect(
                        page.get_by_text(later.conclusion, exact=True)
                    ).to_be_visible()
                    expect(
                        page.get_by_role("heading", name="Changed citation")
                    ).to_be_visible()
                    expect(page.get_by_text("Handover log", exact=True)).to_be_visible()
                    if scripts:
                        for theme in ("light", "dark"):
                            page.emulate_media(color_scheme=theme)
                            self.assert_viewport_reflow(page, engine, theme)
                        page.set_viewport_size({"width": 768, "height": 1024})
                        page.evaluate("document.documentElement.style.fontSize='200%'")
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"), 769
                        )
                        page.emulate_media(forced_colors="active")
                    page.get_by_role("link", name="Changed citation").press("Enter")
                    expect(page.locator("#change-2")).to_be_focused()
                    if scripts:
                        self.capture(page, engine, "citation-zoom")
                    original = page.get_by_role("link", name="Open text").last
                    original.focus()
                    expect(original).to_be_focused()
                    original.press("Enter")
                    page.wait_for_url("**#cited-passage")
                    passage = page.locator("#cited-passage")
                    expect(passage).to_contain_text("Handover at 18:00.")
                    expect(passage).to_be_focused()
                    page.get_by_role("link", name="Back to review").press("Enter")
                    exhibit = page.locator("#exhibit-2-2")
                    expect(exhibit).to_be_visible()
                    expect(exhibit).to_be_focused()
                    page.get_by_role("link", name="Show earlier review only").press(
                        "Enter"
                    )
                    expect(
                        page.get_by_role("heading", name="Reconstruct review")
                    ).to_be_visible()
                    expect(page.get_by_text("Handover log", exact=True)).to_have_count(
                        0
                    )
                    if scripts:
                        page.wait_for_load_state("load")
                        self.db(
                            CaseMembership.objects.filter(
                                case=self.case, user=viewer
                            ).delete
                        )
                        page.evaluate(
                            "document.dispatchEvent(new Event('visibilitychange'))"
                        )
                        expect(
                            page.get_by_role(
                                "heading", name="Your session or access changed"
                            )
                        ).to_be_visible()
                        expect(
                            page.get_by_text(first.conclusion, exact=True)
                        ).to_have_count(0)
                        self.db(
                            CaseMembership.objects.create, case=self.case, user=viewer
                        )
