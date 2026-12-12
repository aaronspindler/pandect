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
                page.goto(self.url("request_activity"))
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
