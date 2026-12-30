"""The calendar and the graph must count the same retained originals."""

from datetime import UTC, date, datetime, timedelta
from itertools import chain
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.tests.test_graph_groups import GroupFixture
from core.evidence.activity_hours import day_hours
from geo.models import VehicleLocationEvidence
from geo.tests.testing import csv_content, parse_csv, publish_locations
from phone.models import ConversationMessageGroup, ConversationMessageMembership
from phone.screenshot_models import ScreenshotMessageContext
from text.models import TextEvidence
from vehicle.models import Vehicle


@override_settings(PANDECT_AIRGAP=True)
class ActivityCalendarTests(GroupFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.route = self.url("chronology")
        self.pair = "pair:" + ":".join(
            sorted([str(self.person.pk), str(self.other.pk)])
        )

    def calendar(self, day="2026-11-01", **params):
        return self.client.get(
            self.route,
            {"view": "calendar", "day": day, "vehicle": self.vehicle.pk} | params,
        )

    def observation(self, instant):
        return VehicleLocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="East entrance",
            vehicle=self.vehicle,
            observed_at=instant,
            address="Synthetic station",
        )

    def test_full_week_counts_distinct_records_before_pagination_and_keeps_links(self):
        start = datetime(2026, 11, 1, 4, tzinfo=UTC)
        messages = [
            self.message(occurred_at=start + timedelta(minutes=i)) for i in range(48)
        ]
        points = [self.observation(start + timedelta(minutes=i)) for i in range(312)]
        self.cite("text-message", messages[-1], repeat=8)
        self.cite("vehicle-location", points[-1], repeat=2)
        self.message(occurred_at=start - timedelta(seconds=1))
        self.observation(start + timedelta(hours=25))
        response = self.calendar(conversation=self.pair, clock="utc")
        week = response.context["days"]
        self.assertEqual(len(week), 7)
        sunday = week[-1]
        self.assertEqual(sunday["day"], date(2026, 11, 1))
        self.assertEqual(week[-2]["messages"]["count"], 1)
        for lane, total in (("messages", 48), ("observations", 312)):
            row = sunday[lane]
            self.assertEqual((row["count"], row["cited"]), (total, 1))
            self.assertEqual(row["coverage"], "Unknown")
            reader = self.client.get(row["url"])
            self.assertEqual(reader.context["day"]["total"], total)
            self.assertContains(reader, "Back to activity calendar")
            last = reader.context["records"].paginator.num_pages
            page = self.client.get(row["url"].split("#")[0] + f"&page={last}")
            self.assertEqual(
                page.context["records"].object_list[-1]["id"],
                (messages if lane == "messages" else points)[-1].pk,
            )
            self.assertIn("citation", page.context["records"].object_list[-1])
            self.assertContains(page, "Back to activity calendar")
        self.assertEqual(
            parse_qs(urlsplit(sunday["url"]).query),
            {
                "day": ["2026-11-01"],
                "zone": ["America/Toronto"],
                "conversation": [self.pair],
                "vehicle": [str(self.vehicle.pk)],
                "clock": ["utc"],
                "view": ["calendar"],
            },
        )
        self.assertEqual(
            self.client.get(sunday["url"]).context["selected"]["day"], sunday["day"]
        )
        self.assertEqual(
            len(self.client.get(response.context["next_week"]).context["days"]), 7
        )
        VehicleLocationEvidence.objects.filter(pk=points[-1].pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        current = self.calendar(conversation=self.pair).context["selected"][
            "observations"
        ]
        self.assertEqual((current["count"], current["cited"]), (311, 0))

    def test_copy_rules_calendar_only_estimates_and_unplaced_records(self):
        for _ in range(2):
            self.context(self.message(), self.export())
        dated = self.message(occurred_at=datetime(2026, 1, 1, 0, tzinfo=UTC))
        self.context(
            dated,
            self.export(),
            raw_timestamp="2026-01-01",
            timezone="Asia/Tokyo",
            native_message_id="date-only",
        )
        copies = [self.message(occurred_at=None) for _ in range(2)]
        group = ConversationMessageGroup.objects.create(
            case=self.case, sender=self.person, recipient=self.other, anchor=copies[0]
        )
        for message in copies:
            ScreenshotMessageContext.objects.create(
                case=self.case,
                message=message,
                import_id=uuid4(),
                position=1,
                app="imessage",
                method_version="1",
                model="test",
                estimated_date=date(2026, 1, 1),
                time_set_at=timezone.now(),
                time_set_by=self.case.owner,
            )
            ConversationMessageMembership.objects.create(
                group=group, message=message, matched_by=self.case.owner
            )
        self.cite("text-message", *copies)
        self.message(occurred_at=None)
        self.observation(None)
        self.client.cookies["pandect_timezone"] = "Pacific/Honolulu"
        response = self.calendar("2026-01-01", conversation=self.pair)
        row = response.context["selected"]["messages"]
        self.assertEqual((row["count"], row["date_only"], row["estimates"]), (2, 1, 1))
        self.assertEqual((row["originals"], row["cited"]), (5, 2))
        self.assertEqual(sum(s["count"] for h in row["hours"] for s in h), 1)
        self.assertContains(response, "1 date only")
        self.assertContains(response, "1 estimated")
        for lane in response.context["lanes"]:
            self.assertContains(self.client.get(lane["unplaced"]), "Unknown date")

    def test_same_named_exports_keep_their_identities_and_explicit_zone(self):
        for hour in (5, 10):
            document = self.export()
            message = self.message(
                group_source=document,
                recipient=None,
                occurred_at=datetime(2026, 11, 1, hour, tzinfo=UTC),
            )
            self.context(message, document, timezone="Asia/Tokyo")
        groups = list(self.graph().context["groups"])
        self.assertEqual(len(groups), 2)
        counts = []
        for group in groups:
            result = self.calendar(
                conversation=group.key, zone="America/Vancouver", clock="utc"
            )
            self.assertContains(result, group.label)
            row = result.context["selected"]["messages"]
            counts.append(row["count"])
            if row["count"]:
                reader = self.client.get(row["url"])
                self.assertEqual(reader.context["zone"], "America/Vancouver")
                self.assertEqual(reader.context["group"].key, group.key)
        self.assertEqual(sorted(counts), [0, 1])

    def test_display_zone_aliases_use_timeline_boundaries_on_both_screens(self):
        # PostgreSQL can interpret CET as a fixed offset and lack Canada/Eastern.
        for zone, midnight in (
            ("CET", datetime(2026, 7, 3, 22, tzinfo=UTC)),
            ("Canada/Eastern", datetime(2026, 7, 4, 4, tzinfo=UTC)),
            ("Asia/Calcutta", datetime(2026, 7, 3, 18, 30, tzinfo=UTC)),
        ):
            with self.subTest(zone=zone):
                for moment in (midnight - timedelta(seconds=1), midnight):
                    self.message(occurred_at=moment)
                    self.observation(moment)
                response = self.calendar(
                    "2026-07-04", zone=zone, conversation=self.pair, clock="utc"
                )
                self.assertEqual(response.status_code, 200)
                for lane in ("messages", "observations"):
                    row = response.context["selected"][lane]
                    self.assertEqual(row["hours"][0][0]["count"], 1)
                    page = self.client.get(row["url"])
                    self.assertEqual(page.context["zone"], zone)
                    self.assertEqual(page.context["day"]["total"], row["count"])
                    self.assertEqual(page.context["records"][0]["when"], midnight)

    def test_rollback_past_midnight_keeps_both_parts_of_each_date(self):
        midnight = datetime(2006, 10, 29, 2, 30, tzinfo=UTC)
        originals = [
            self.observation(midnight + timedelta(minutes=minutes))
            for minutes in (-5, 0, 10, 60)
        ]
        week = self.calendar("2006-10-29", zone="America/St_Johns").context["days"]
        for day, hour, expected in (
            (week[-2], 23, originals[::2]),
            (week[-1], 0, originals[1::2]),
        ):
            row = day["observations"]
            self.assertEqual([slot["count"] for slot in row["hours"][hour]], [1, 1])
            page = self.client.get(row["url"])
            self.assertEqual(
                [item["id"] for item in page.context["records"]],
                [item.pk for item in expected],
            )

    def test_actual_local_hours_survive_utc_clock_and_unrelated_browser_timezone(self):
        self.client.cookies["pandect_timezone"] = "Asia/Tokyo"
        for hour in (5, 6):
            self.observation(datetime(2026, 11, 1, hour, 30, tzinfo=UTC))
        fall = self.calendar(clock="utc").context["selected"]["observations"]["hours"]
        self.assertEqual(sum(map(len, fall)), 25)
        self.assertEqual([entry["count"] for entry in fall[1]], [1, 1])
        self.assertEqual([entry["offset"] for entry in fall[1]], ["−04:00", "−05:00"])
        spring = self.calendar("2026-03-08")
        hours = spring.context["selected"]["observations"]["hours"]
        self.assertEqual(sum(map(len, hours)), 23)
        self.assertEqual(hours[2], [])
        self.assertContains(spring, "Skipped hour")

    def test_coverage_needs_an_active_explicit_statement_for_the_exact_source(self):
        rows = [
            parse_csv(
                csv_content(**{"Created Time": f"2026-11-0{day} 05:30:00"}), "UTC"
            )[0].raw
            for day in (2, 4)
        ]
        batch = publish_locations(self.vehicle, self.case.owner, "points.csv", *rows)

        def week():
            return [
                day["observations"]
                for day in self.calendar("2026-11-03").context["days"]
            ]

        before = week()
        self.assertEqual([d["count"] for d in before], [1, 0, 1, 0, 0, 0, 0])
        self.assertEqual({d["coverage"] for d in before}, {"Unknown"})
        receipt = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Collector statement",
            body=f"Continuous collection for export SHA-256 {batch.document.sha256}\n"
            "From 2026-11-02T05:00:00Z until 2026-11-04T07:30:00Z",
        )
        monday, tuesday, wednesday, thursday, *_ = week()
        self.assertEqual(monday["coverage"], "Reported")
        self.assertEqual(monday["hours"][1][0]["coverage"], "Reported")
        self.assertEqual(monday["hours"][1][0]["count"], 0)
        self.assertEqual((tuesday["count"], tuesday["coverage"]), (0, "Reported"))
        self.assertEqual((wednesday["count"], wednesday["coverage"]), (1, "Partial"))
        self.assertEqual(wednesday["hours"][2][0]["coverage"], "Partial")
        self.assertEqual(wednesday["hours"][3][0]["coverage"], "Unknown")
        self.assertEqual(thursday["coverage"], "Unknown")
        self.assertContains(self.calendar("2026-11-03"), receipt.title)
        TextEvidence.objects.filter(pk=receipt.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        self.assertEqual({d["coverage"] for d in week()}, {"Unknown"})

    def test_only_one_unambiguous_source_can_support_reported_coverage(self):
        message = self.message()
        document = self.export()
        self.context(message, document)
        body = (
            f"Continuous collection for export SHA-256 {document.sha256}\r\n"
            "From 2026-01-01T05:00:00Z until 2026-01-02T05:00:00Z"
        )

        def coverage():
            return self.calendar("2026-01-01", conversation=self.pair).context[
                "selected"
            ]["messages"]["coverage"]

        for case in (self.other_case, self.case):
            TextEvidence.objects.create(
                case=case, uploaded_by=case.owner, title="Receipt", body=body
            )
            self.assertEqual(coverage(), "Reported" if case == self.case else "Unknown")
        self.context(message, self.export("Second copy"), linked_existing=True)
        self.assertEqual(coverage(), "Unknown")

    def test_malformed_interval_wrong_export_and_conflicting_receipts_abstain(self):
        document = self.export()
        self.context(self.message(), document)
        body = (
            "Continuous collection for export SHA-256 {}\n"
            "From 2026-01-01T05:00:00Z until 2026-01-02T05:00:00Z"
        )
        for value in (
            body.format("0" * 64),
            body.format(document.sha256).replace("01-02", "02-30"),
            body.format(document.sha256),
        ):
            TextEvidence.objects.create(
                case=self.case, uploaded_by=self.case.owner, title="Receipt", body=value
            )
            selected = self.calendar("2026-01-01", conversation=self.pair).context[
                "selected"
            ]
            self.assertEqual(selected["messages"]["coverage"], "Unknown")

    def test_half_hour_shift_and_skipped_date_keep_exact_bounds(self):
        spring = self.calendar("2026-10-04", zone="Australia/Lord_Howe")
        self.assertContains(spring, "02:30 · 30 min")
        autumn = self.calendar("2026-04-05", zone="Australia/Lord_Howe", clock="utc")
        self.assertContains(autumn, "01:30 · 30 min")
        self.assertContains(autumn, "UTC+10:30")
        self.assertContains(autumn, "UTC+11:00")
        data = day_hours(date(2026, 4, 5), ZoneInfo("Australia/Lord_Howe"), None)
        hours = list(chain.from_iterable(data["hours"]))
        self.assertEqual(len(data["hours"][1]), 2)
        self.assertEqual(
            sum((s["end"] - s["start"] for s in hours), timedelta()),
            timedelta(hours=24, minutes=30),
        )
        skipped = day_hours(date(2011, 12, 30), ZoneInfo("Pacific/Apia"), None)
        self.assertFalse(any(skipped["hours"]))
        self.assertEqual(skipped["coverage"], "Unknown")

    def test_calendar_never_shows_a_prefix_when_the_limit_is_exceeded(self):
        self.observation(datetime(2026, 11, 1, 5, tzinfo=UTC))
        self.observation(datetime(2026, 11, 1, 6, tzinfo=UTC))
        with patch("core.evidence.activity_calendar.MAX_WEEK_ORIGINALS", 1):
            result = self.calendar()
        self.assertContains(result, "Calendar totals unavailable", status_code=503)
        self.assertNotIn("days", result.context)

    def test_first_and_last_complete_weeks_keep_all_days_selectable(self):
        first = self.calendar("0001-01-14")
        self.assertFalse(first.context["previous_week"])
        self.assertTrue(first.context["next_week"])
        last = self.calendar("9999-12-24")
        self.assertFalse(last.context["next_week"])
        weekend = self.client.get(last.context["days"][-1]["url"])
        self.assertEqual(weekend.status_code, 200)
        previous = self.client.get(weekend.context["previous_week"])
        self.assertEqual(
            previous.context["next_week"], weekend.context["selected"]["url"]
        )
        self.assertEqual(self.calendar("9999-12-27").status_code, 400)

    def test_access_bad_filters_and_expensive_requests(self):
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            self.assertContains(self.calendar(), "Activity calendar")
        foreign = Vehicle.objects.create(case=self.other_case, model="Other vehicle")
        for params in (
            {"vehicle": foreign.pk},
            {"conversation": self.pair},
            {"day": "0001-01-01"},
        ):
            response = self.calendar(**params)
            self.assertEqual(response.status_code, 400)
            self.assertNotContains(response, foreign.model, status_code=400)
        with patch("core.analysis.graph_groups.reserve_request", return_value=False):
            self.assertEqual(self.calendar().status_code, 429)
        self.assertEqual(self.calendar(zone="not-a-zone").status_code, 404)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.calendar().status_code, 404)
        self.login("outsider")
        self.assertEqual(self.calendar().status_code, 404)
