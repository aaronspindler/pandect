"""A day map lists whole, currently accessible trips in local calendar time."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase
from django.utils import timezone

from cases.models import CaseMembership
from geo.report_forms import trip_day_bounds
from geo.tests.test_map import SavedTripFixtures
from geo.trip_models import VehicleTripInput
from vehicle.models import Vehicle


class TripDayTests(SavedTripFixtures, TestCase):
    def setUp(self):
        self.client.force_login(self.viewer)
        self.client.cookies["pandect_timezone"] = "America/Toronto"

    def day_page(self, day="2026-11-01", **params):
        return self.client.get(self.url, {"mode": "day", "day": day} | params)

    def test_day_preserves_overnight_trip_and_excludes_next_midnight(self):
        overnight, _ = self.add_trip(minute=-481, count=61)
        late, _ = self.add_trip(minute=1019)
        following, _ = self.add_trip(minute=1020)
        self.add_trip(minute=4000, state="archived")
        # The fall-back day starts at 04:00 UTC and ends at 05:00 UTC.
        response = self.day_page()
        trips = response.context["trips"]
        self.assertEqual(
            [row["id"] for row in trips],
            [str(overnight.pk), str(self.trip.pk), str(late.pk)],
        )
        self.assertEqual(trips[0]["source_count"], 61)
        self.assertEqual(response.context["day"], date(2026, 11, 1))
        self.assertEqual(response.context["timezone_name"], "America/Toronto")
        next_page = self.client.get(response.context["next_day_url"])
        self.assertEqual(
            [row["id"] for row in next_page.context["trips"]], [str(following.pk)]
        )
        default = self.client.get(self.url, {"mode": "day"})
        self.assertRedirects(default, response.context["next_day_url"])
        with timezone.override("America/Toronto"):
            start, end = trip_day_bounds(date(2026, 3, 8))
        self.assertEqual(end - start, timedelta(hours=23))

    def test_day_numbering_paging_and_return_to_source_trip(self):
        for minute in range(1, 14):
            self.add_trip(minute=minute)
        filters = {"vehicle_id": str(self.vehicle.pk)}
        first = self.day_page(**filters)
        self.assertEqual(first.context["page_obj"].paginator.count, 14)
        self.assertEqual(
            [item["day_color"] for item in first.context["trips"]], list(range(12))
        )
        second = self.day_page(page="2", **filters)
        self.assertEqual(
            [row["day_number"] for row in second.context["trips"]], [13, 14]
        )
        row = second.context["trips"][0]
        detail = self.client.get(row["detail_url"])
        back = self.client.get(detail.context["back_url"])
        self.assertEqual(back.context["trips"][0]["id"], row["id"])
        self.assertEqual(
            urlsplit(detail.context["back_url"]).fragment, "trip-" + row["id"]
        )
        geometry = self.client.get(row["detail_url"], HTTP_ACCEPT="application/json")
        self.assertEqual(geometry.json()["source_count"], 3)
        previous = parse_qs(urlsplit(second.context["previous_day_url"]).query)
        self.assertEqual(
            previous,
            {
                "mode": ["day"],
                "vehicle_id": [filters["vehicle_id"]],
                "day": ["2026-10-31"],
            },
        )

    def test_vehicle_with_no_trips_defaults_to_its_viewers_local_today(self):
        vehicle = Vehicle.objects.create(case=self.case, make="Unobserved vehicle")
        with patch.object(
            timezone, "now", return_value=datetime(2026, 12, 3, 1, tzinfo=UTC)
        ):
            response = self.client.get(
                self.url, {"mode": "day", "vehicle_id": vehicle.pk}, follow=True
            )
        self.assertEqual(response.context["day"], date(2026, 12, 2))
        self.assertEqual(response.context["trips"], [])
        self.assertEqual(
            response.context["form"]["vehicle_id"].value(), str(vehicle.pk)
        )

    def test_invalid_or_unavailable_inputs_expose_no_day_records(self):
        foreign = Vehicle.objects.create(case=self.other, make="Other vehicle")
        rejected = self.day_page(vehicle_id=str(foreign.pk))
        self.assertIn("vehicle_id", rejected.context["form"].errors)
        self.assertEqual(rejected.context["trips"], [])
        for day in ("invalid", "9999-12-31", ""):
            with self.subTest(day=day):
                result = self.day_page(day)
                self.assertIn("day", result.context["form"].errors)
                self.assertEqual(result.context["trips"], [])
        self.assertFalse(self.day_page("0001-01-01").context["previous_day_url"])
        self.assertFalse(self.day_page("9999-12-30").context["next_day_url"])
        self.client.cookies["pandect_timezone"] = "Pacific/Apia"
        skipped = self.day_page("2011-12-30")
        start, end = skipped.context["form"].day_bounds
        self.assertEqual(start, end)
        self.assertEqual(skipped.context["trips"], [])
        self.client.cookies["pandect_timezone"] = "America/Toronto"
        VehicleTripInput.objects.filter(generation=self.generation).update(
            sha256="0" * 64
        )
        self.assertEqual(self.day_page().context["trips"], [])
        CaseMembership.objects.filter(case=self.case, user=self.viewer).delete()
        self.assertEqual(self.day_page().status_code, 404)
