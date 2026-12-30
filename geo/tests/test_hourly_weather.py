"""Rehearse explicit UTC requests and reject rows that cannot answer one."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import SimpleTestCase

from geo.tests.hourly_weather import (
    CLAIM,
    STATIONS,
    VENUE,
    assess,
    example,
    fixture,
    hour_request,
    nearby,
    nearest,
)


class HourlyStudyTests(SimpleTestCase):
    def setUp(self):
        self.station, self.other = STATIONS
        self.hour = CLAIM.replace(minute=0)

    def check(self, response, hour=None):
        return assess(
            self.station,
            hour or self.hour,
            response,
            VENUE,
            CLAIM,
            retrieved="2026-12-30T01:51:01Z",
        )

    def test_request_contains_only_the_chosen_station_and_utc_hour(self):
        close, far = nearby(VENUE, STATIONS)
        self.assertEqual(close["id"], "6049443")
        self.assertEqual(far["id"], "6048262")
        self.assertAlmostEqual(close["distance_m"], 8504, delta=1)
        self.assertAlmostEqual(far["distance_m"], 11667, delta=1)
        url = urlsplit(hour_request(self.station, self.hour))
        self.assertEqual(url.netloc, "api.weather.gc.ca")
        self.assertEqual(
            parse_qs(url.query),
            {
                "CLIMATE_IDENTIFIER": ["6049443"],
                "UTC_DATE": ["2024-01-01T12:00:00"],
                "f": ["json"],
                "limit": ["1"],
            },
        )
        with self.assertRaises(ValueError):
            hour_request(self.station, self.hour.replace(tzinfo=None))
        with self.assertRaises(ValueError):
            hour_request(self.station, CLAIM)

    def test_discrepancy_gap_and_wrong_station_never_supply_readings(self):
        shifted = self.check(fixture(17))
        self.assertEqual(shifted["reported_utc"], "2024-01-01T17:00:00")
        self.assertEqual(shifted["issue"], "Different UTC hour")
        self.assertNotIn("temperature", shifted)
        for changes in (
            {"CLIMATE_IDENTIFIER": self.other["id"]},
            {"STN_ID": self.other["stn"]},
            {"UTC_DATE": "2023-01-01T12:00:00"},
            {"UTC_DATE": None},
            {"TEMP": False},
            {"TEMP_FLAG": []},
            {"LOCAL_DATE": "bad"},
            {"STATION_NAME": self.other["name"]},
            {"PRECIP_AMOUNT": -1},
        ):
            with self.subTest(changes=changes):
                reply = fixture(12)
                reply["features"][0]["properties"].update(changes)
                self.assertIn("issue", self.check(reply))
        bad = fixture(12)
        bad["features"] *= 2
        for payload in (
            bad,
            None,
            {},
            {"features": []},
            fixture(12) | {"numberMatched": 2},
            fixture(12) | {"numberMatched": True},
        ):
            self.assertIn("issue", self.check(payload))
        self.assertFalse(nearest([shifted]))

    def test_nearest_reading_is_not_replaced_to_fill_an_unknown_amount(self):
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
            patch("socket.socket.connect", side_effect=AssertionError("network")),
        ):
            case = example()
        self.assertEqual(case["gap"]["issue"], "No observation")
        self.assertIn("datetime=", case["shifted"]["request"])
        self.assertNotIn("UTC_DATE", case["shifted"]["request"])
        rows = case["hours"]
        self.assertEqual(rows[1]["reported_utc"], "2024-01-01T12:00:00")
        self.assertEqual([r["minutes"] for r in rows], [-67, -7, 53])
        self.assertEqual([r["temperature"] for r in rows], [-9.4, -8.8, -8.6])
        self.assertEqual(nearest(rows), [rows[1]])
        self.assertAlmostEqual(rows[1]["distance_m"], 8537, delta=1)
        self.assertIsNone(rows[1]["precipitation"])
        self.assertIsNone(rows[1]["precipitation_flag"])
        self.assertEqual(rows[1]["weather"], "NA")
        self.assertEqual(rows[1]["local"], "2024-01-01 07:00:00")
        self.assertEqual(case["summer"]["precipitation"], 0)
        self.assertIsNone(case["summer"]["minutes"])
        self.assertEqual(nearest([*rows, case["summer"]]), [rows[1]])
        self.assertEqual(case["summer"]["local"], "2024-07-01 07:00:00")
        self.assertEqual(case["summer"]["civil"], "2024-07-01T08:00:00-04:00")
        self.assertIn(
            "Data Source: Environment and Climate Change Canada", case["credit"]
        )
        self.assertIn("licence", case["licence"])

    def test_preserve_flags_and_ties_even_when_an_hour_is_missing(self):
        reply = fixture(12)
        reply["features"][0]["properties"].update(
            PRECIP_AMOUNT=0, PRECIP_AMOUNT_FLAG="T", TEMP_FLAG="E"
        )
        result = self.check(reply)
        self.assertEqual(result["precipitation_flag"], "T")
        self.assertEqual(result["temperature_flag"], "E")
        claim = datetime(2024, 1, 1, 12, 30, tzinfo=UTC)
        rows = [
            assess(
                self.station,
                self.hour + timedelta(hours=i),
                fixture(12 + i),
                VENUE,
                claim,
                retrieved="2026-12-30T01:51:01Z",
            )
            for i in (0, 1)
        ]
        self.assertEqual(nearest(rows), rows)
        self.assertEqual(nearest([rows[0], self.check(None)]), [rows[0]])
