import os
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.tests.testing import verify_test_email
from request_activity.store import StoreUnavailable

EVENT_ID = UUID("226a35ba-b612-42b4-ac81-f915fe6ba0ae")
OBSERVED_AT = datetime(2026, 11, 25, 18, 30, tzinfo=UTC)
FINGERPRINT = "v1:" + "a" * 64


@override_settings(PANDECT_REQUEST_ACTIVITY_ENABLED=True)
class RequestActivityAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.operator = user_model.objects.create_user("operator", is_staff=True)
        cls.staff = user_model.objects.create_user("staff", is_staff=True)
        cls.superuser = user_model.objects.create_superuser("superuser")
        cls.investigator = user_model.objects.create_user("investigator")
        for user in (cls.operator, cls.staff, cls.superuser):
            verify_test_email(user)
        cls.group = Group.objects.create(name="Request activity operators")
        cls.operator.groups.add(cls.group)
        cls.investigator.groups.add(cls.group)

    def setUp(self):
        self.url = reverse("request_activity")
        reader_patch = patch("request_activity.views.Reader")
        self.open_reader = reader_patch.start()
        self.addCleanup(reader_patch.stop)
        self.reader = self.open_reader.return_value.__enter__.return_value
        self.reader.health.return_value = None
        self.reader.lookup.return_value = SimpleNamespace(
            rows=(), first_seen=None, last_seen=None, next_cursor=None
        )
        self.reader.gaps.return_value = ()
        self.record = SimpleNamespace(
            event_id=EVENT_ID,
            occurred_at=OBSERVED_AT,
            method="POST",
            route="cases",
            status=200,
            ip="192.0.2.11",
            fingerprint=FINGERPRINT,
            account_id=self.investigator.pk,
            details={
                "path": "/cases/example/search/",
                "query": "q=private%20term",
                "headers": [
                    ["custom", "<script>unsafe</script>"],
                    ["custom", "second"],
                ],
                "body": {"state": "complete", "captured_bytes": 7, "observed_bytes": 7},
            },
        )
        self.reader.get.return_value = self.record
        self.detail = reverse("request_activity_detail", args=[EVENT_ID])
        self.body = reverse("request_activity_body", args=[EVENT_ID])
        self.delete = reverse("request_activity_delete", args=[EVENT_ID])

    def test_all_routes_require_verified_active_superuser_on_each_request(self):
        for user, status in (
            (self.staff, 403),
            (self.operator, 403),
            (self.investigator, 302),
        ):
            self.client.force_login(user)
            for url in (self.url, self.detail, self.body, self.delete):
                with self.subTest(user=user, url=url):
                    self.assertEqual(self.client.get(url).status_code, status)
        self.open_reader.assert_not_called()
        self.client.force_login(self.superuser)
        self.assertContains(
            self.client.get(reverse("admin:index")), f'href="{self.url}"'
        )
        self.assertContains(self.client.get(self.detail), "q=private%20term")
        self.superuser.is_superuser = False
        self.superuser.save(update_fields=["is_superuser"])
        for url in (self.url, self.detail, self.body, self.delete):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(
            self.client.get(reverse("admin:index")), f'href="{self.url}"'
        )

    @override_settings(PANDECT_REQUEST_ACTIVITY_ENABLED=False)
    def test_retained_history_remains_searchable_when_capture_is_off(self):
        self.client.force_login(self.superuser)
        self.assertContains(
            self.client.get(self.url), "New request capture is disabled"
        )
        self.assertContains(self.client.get(self.detail), "q=private%20term")
        self.assertContains(
            self.client.get(reverse("admin:index")), f'href="{self.url}"'
        )

    def test_search_and_older_page_are_exact_private_posts(self):
        self.client.force_login(self.superuser)
        self.reader.lookup.return_value = SimpleNamespace(
            rows=(
                SimpleNamespace(
                    event_id=EVENT_ID,
                    account_id=None,
                    details={},
                    occurred_at=OBSERVED_AT,
                    method="GET",
                    status=200,
                    route="home",
                    ip="2001:db8::4",
                    fingerprint=FINGERPRINT,
                ),
            ),
            first_seen=OBSERVED_AT,
            last_seen=OBSERVED_AT,
            next_cursor=(OBSERVED_AT, EVENT_ID),
        )
        filters = {
            "ip": "2001:0db8::4",
            "fingerprint": FINGERPRINT,
            "start": "2026-11-24",
            "end": "2026-11-25",
        }
        response = self.client.post(self.url, filters)
        self.assertContains(response, self.detail)
        self.assertContains(response, "First seen")
        self.assertContains(response, "2001:db8::4")
        self.assertContains(response, "Show older requests")
        self.assertNotContains(response, "?ip=")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.reader.lookup.assert_called_once_with(
            account_id=None,
            ip="2001:db8::4",
            fingerprint=FINGERPRINT,
            after=datetime(2026, 11, 24, tzinfo=UTC),
            before=datetime(2026, 11, 26, tzinfo=UTC),
            cursor=None,
            limit=50,
        )

        self.client.post(
            self.url, {**filters, "cursor": f"{OBSERVED_AT.isoformat()}|{EVENT_ID}"}
        )
        self.assertEqual(
            self.reader.lookup.call_args.kwargs["cursor"], (OBSERVED_AT, EVENT_ID)
        )

    def test_filtered_request_returns_with_cursor_without_url_parameters(self):
        self.client.force_login(self.superuser)
        cursor = f"{OBSERVED_AT.isoformat()}|{EVENT_ID}"
        response = self.client.post(self.detail, {"cursor": cursor, "ip": "192.0.2.11"})
        self.assertContains(response, "Back to filtered requests")
        self.assertContains(response, f'name="cursor" value="{cursor}"')
        self.assertContains(response, 'name="ip" value="192.0.2.11"')
        self.assertNotContains(response, "?ip=")
        self.assertNotContains(
            self.client.get(self.detail), "Back to filtered requests"
        )

    def test_get_query_parameters_do_not_drive_private_search(self):
        self.client.force_login(self.superuser)
        response = self.client.get(self.url, {"ip": "198.51.100.24"})
        self.assertNotContains(response, "198.51.100.24")
        self.assertIsNone(self.reader.lookup.call_args.kwargs["ip"])

    def test_durable_start_shows_when_the_completion_has_not_arrived(self):
        self.client.force_login(self.superuser)
        self.record.status = None
        self.record.details = {"path": "/example/", "outcome": "pending"}
        self.reader.lookup.return_value.rows = (self.record,)
        self.assertContains(self.client.get(self.url), "Completion unrecorded")
        self.assertContains(self.client.get(self.detail), "Completion unrecorded")
        self.assertEqual(self.client.get(self.body).status_code, 404)

    def test_invalid_filters_and_direct_mutation_never_query_history(self):
        self.client.force_login(self.superuser)
        for data, message in (
            ({"ip": "wrong"}, "Enter a valid IPv4 or IPv6 address."),
            ({"fingerprint": "v1:wrong"}, "Enter a complete versioned fingerprint."),
            (
                {"start": "2026-11-25", "end": "2026-11-24"},
                "Enter a date on or after the start date.",
            ),
            ({"cursor": "invalid"}, "Start a new search to reset the page."),
        ):
            with self.subTest(data=data):
                self.assertContains(
                    self.client.post(self.url, data), message, status_code=400
                )
        self.assertEqual(self.client.delete(self.url).status_code, 405)
        self.open_reader.assert_not_called()

    def test_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        response = client.post(self.url, {"ip": "198.51.100.24"})
        self.assertEqual(response.status_code, 403)
        self.open_reader.assert_not_called()

    def test_store_outage_is_distinct_from_empty_results(self):
        self.client.force_login(self.superuser)
        self.assertContains(
            self.client.post(self.url, {"ip": "198.51.100.24"}),
            "No requests match this search.",
        )
        self.open_reader.side_effect = StoreUnavailable("hidden result details")
        response = self.client.get(self.url)
        self.assertContains(
            response, "Request history is temporarily unavailable.", status_code=503
        )
        self.assertNotContains(response, "hidden result details", status_code=503)
        self.assertNotContains(response, "No request records", status_code=503)

    @override_settings(PANDECT_REQUEST_ACTIVITY_ENABLED=False)
    def test_disabled_capture_still_reports_unavailable_history(self):
        self.client.force_login(self.superuser)
        self.open_reader.side_effect = StoreUnavailable("database unavailable")
        self.assertContains(
            self.client.get(self.url),
            "history is temporarily unavailable",
            status_code=503,
        )

    def test_search_by_account_username_or_uuid(self):
        self.client.force_login(self.superuser)
        for value in (self.investigator.username, str(self.investigator.pk)):
            self.assertEqual(
                self.client.post(self.url, {"account": value}).status_code, 200
            )
            self.assertEqual(
                self.reader.lookup.call_args.kwargs["account_id"], self.investigator.pk
            )
        self.assertContains(
            self.client.post(self.url, {"account": "absent"}),
            "existing username",
            status_code=400,
        )

    def test_only_request_history_and_known_gap_intervals_are_displayed(self):
        self.client.force_login(self.superuser)
        self.reader.gaps.return_value = (
            SimpleNamespace(started_at=OBSERVED_AT, last_at=OBSERVED_AT),
        )
        self.reader.health.return_value = {
            "heartbeat_at": OBSERVED_AT,
            "last_gap_at": OBSERVED_AT,
            "queued_oldest_at": OBSERVED_AT,
            "queued_count": 6,
            "stale": True,
        }
        response = self.client.get(self.url)
        self.assertNotContains(response, "Repeat fingerprints")
        self.assertContains(response, "Known capture gaps")
        self.assertContains(response, "6 buffered records")
        self.assertContains(response, "Capture status is stale.")

        self.reader.health.side_effect = StoreUnavailable
        response = self.client.get(self.url)
        self.assertContains(response, "Known capture gaps")
        self.assertContains(response, "Capture status is unavailable.")

    def test_details_and_download_escape_inputs_and_require_a_retained_body(self):
        self.client.force_login(self.superuser)
        response = self.client.get(self.detail)
        self.assertContains(response, "&lt;script&gt;unsafe&lt;/script&gt;")
        self.assertContains(response, self.body)
        with patch(
            "request_activity.views.open_body", return_value=BytesIO(b"example")
        ):
            response = self.client.get(self.body)
            self.assertEqual(response["Content-Type"], "application/octet-stream")
            self.assertIn("attachment", response["Content-Disposition"])
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(b"".join(response.streaming_content), b"example")
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": directory}),
        ):
            body = Path(directory) / f"{EVENT_ID}.body"
            body.write_bytes(b"exam")
            body.chmod(0o600)
            self.assertContains(
                self.client.get(self.body), "temporarily unavailable", status_code=503
            )
        self.record.details = {}
        self.assertContains(
            self.client.get(self.detail), "predates detailed request capture"
        )
        self.assertEqual(self.client.get(self.body).status_code, 404)
        self.reader.get.return_value = None
        self.assertEqual(self.client.get(self.detail).status_code, 404)

    def test_older_capture_gaps_on_one_day_remain_accessible(self):
        self.client.force_login(self.superuser)
        intervals = [
            SimpleNamespace(
                started_at=OBSERVED_AT - timedelta(seconds=index), last_at=OBSERVED_AT
            )
            for index in range(21)
        ]
        self.reader.gaps.return_value = intervals
        filters = {"start": OBSERVED_AT.date().isoformat(), "ip": "192.0.2.7"}
        response = self.client.post(self.url, filters)
        self.assertContains(response, "Show older capture gaps")
        self.assertEqual(len(response.context["gaps"]), 20)
        cursor = response.context["next_gap_cursor"]
        self.assertEqual(cursor, intervals[19].started_at.isoformat())
        self.reader.gaps.return_value = intervals[20:]
        response = self.client.post(self.url, {**filters, "gap_cursor": cursor})
        self.reader.gaps.assert_called_with(
            after=OBSERVED_AT.replace(hour=0, minute=0, second=0, microsecond=0),
            before=intervals[19].started_at,
            limit=21,
        )
        self.assertNotContains(response, "Show older capture gaps")
        self.assertEqual(response.context["gaps"], intervals[20:])

    @patch("request_activity.views.delete_event", return_value=True)
    def test_explicit_superuser_deletion_requires_a_confirmed_csrf_protected_post(
        self, delete
    ):
        self.client.force_login(self.superuser)
        self.assertContains(self.client.get(self.delete), "Delete this request record?")
        self.assertEqual(self.client.post(self.delete, {}).status_code, 400)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        self.assertEqual(
            client.post(self.delete, {"confirm": str(EVENT_ID)}).status_code, 403
        )
        delete.assert_not_called()
        self.assertRedirects(
            self.client.post(self.delete, {"confirm": str(EVENT_ID)}), self.url
        )
        delete.assert_called_once_with(EVENT_ID)
