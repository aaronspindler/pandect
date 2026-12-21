"""Superuser request history navigation and detail disclosure in admin."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect

from config.tests.browser_base import BrowserTestCase


class RequestHistoryBrowserTests(BrowserTestCase):
    artifact_subdirectory = "request-history"

    @patch("request_activity.views.Reader")
    def test_inspect_request_and_follow_its_account(self, reader_factory):
        owner = self.make_user("audit-reviewer")
        owner.is_superuser = owner.is_staff = True
        owner.save(update_fields=("is_staff", "is_superuser"))
        record = SimpleNamespace(
            event_id=uuid4(),
            occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
            method="POST",
            status=200,
            route="cases",
            ip="192.0.2.19",
            fingerprint="v1:" + "a" * 64,
            account_id=uuid4(),
            details={
                "path": "/cases/example/search/",
                "query": "q=witness",
                "headers": [["x-review-fixture", "retained-value"]],
                "body": {"state": "empty", "captured_bytes": 0, "observed_bytes": 0},
            },
        )
        reader = reader_factory.return_value.__enter__.return_value
        reader.health.return_value = {"stale": True, "queued_count": 0}
        reader.lookup.return_value = SimpleNamespace(
            rows=(record,), first_seen=None, last_seen=None, next_cursor=None
        )
        gaps = [
            SimpleNamespace(
                started_at=record.occurred_at - timedelta(minutes=offset),
                last_at=record.occurred_at - timedelta(minutes=offset),
            )
            for offset in range(21)
        ]
        reader.gaps.side_effect = lambda *, after, before, limit: [
            gap for gap in gaps if before is None or gap.started_at < before
        ][:limit]
        reader.get.return_value = record
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page, owner)
                page.goto(self.url("admin:index"))
                page.get_by_role("link", name="Request activity").click()
                history = page.get_by_role("table", name="Request history")
                history.get_by_text("Fingerprint", exact=True).press("Enter")
                expect(history.get_by_text(record.fingerprint)).to_be_visible()
                for width, height in ((1440, 900), (768, 1024), (320, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        history.evaluate(
                            "table => table.scrollWidth - table.clientWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"request-list-{width}-{height}")
                page.get_by_role("link", name="2026-01-01 00:00:00").click()
                expect(page.get_by_text("retained-value")).to_be_visible()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"request-detail-{width}-{height}")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                page.get_by_role("link", name="Delete request").click()
                expect(
                    page.get_by_text(str(record.event_id), exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="Cancel").click()
                page.get_by_role("button", name=str(record.account_id)).click()
                expect(page.get_by_label("Pandect account")).to_have_value(
                    str(record.account_id)
                )
                expect(
                    page.get_by_role("heading", name="Request history")
                ).to_be_visible()
                page.get_by_role("button", name="2026-01-01 00:00:00").click()
                page.get_by_role("button", name="Back to filtered requests").click()
                expect(page.get_by_label("Pandect account")).to_have_value(
                    str(record.account_id)
                )
                older_gaps = page.get_by_role("button", name="Show older capture gaps")
                for width, height in ((320, 844), (1440, 900)):
                    page.set_viewport_size({"width": width, "height": height})
                    older_gaps.focus()
                    expect(older_gaps).to_be_in_viewport()
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"capture-gaps-{width}-{height}")
                older_gaps.press("Enter")
                expect(page.get_by_text("23:40:00", exact=False)).to_be_visible()
                expect(page.get_by_label("Pandect account")).to_have_value(
                    str(record.account_id)
                )

    @patch("request_activity.views.Reader")
    def test_advanced_filters_stay_visible_after_errors_without_scripts(
        self, reader_factory
    ):
        owner = self.make_user("audit-search")
        owner.is_superuser = owner.is_staff = True
        owner.save(update_fields=("is_staff", "is_superuser"))
        reader = reader_factory.return_value.__enter__.return_value
        reader.lookup.return_value = SimpleNamespace(rows=(), next_cursor=None)
        reader.gaps.return_value = ()
        reader.health.return_value = None
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page, owner)
                page.set_viewport_size({"width": 320, "height": 844})
                page.goto(self.url("request_activity"))
                page.get_by_text("Filter by date or fingerprint").press("Enter")
                fingerprint = page.get_by_label("Versioned fingerprint")
                search = page.get_by_role("button", name="Search", exact=True)
                fingerprint.fill("partial-value")
                search.press("Enter")
                expect(
                    page.get_by_text("Enter a complete versioned fingerprint.")
                ).to_be_visible()
                value = "v1:" + "b" * 64
                fingerprint.fill(value)
                search.press("Enter")
                expect(
                    page.get_by_text("No requests match this search.")
                ).to_be_visible()
                expect(fingerprint).to_be_visible()
                expect(fingerprint).to_have_value(value)
                expect(page).to_have_url(self.url("request_activity"))
