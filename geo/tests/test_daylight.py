"""Two readings of a caption time, with no choice of AM, PM or daylight fold."""

from datetime import date, datetime
from unittest.mock import patch

from django.test import SimpleTestCase

from geo.tests.daylight import clock, direction, position

TORONTO = (43.65, -79.38)
MARCH = date(2026, 3, 12)


class DaylightTests(SimpleTestCase):
    def readings(self, literal, day=MARCH, point=TORONTO, **changes):
        inputs = dict(
            literal=literal,
            day=day,
            zone="America/Toronto",
            point=point,
            date_source="Permit, line 2",
            position_source="Site plan A",
            minutes=15,
        )
        return clock(**(inputs | changes))

    def test_caption_has_two_readings_with_separate_independent_reference(self):
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
            patch("socket.socket.connect", side_effect=AssertionError("network")),
        ):
            report = self.readings("5:56")
        self.assertEqual(report["literal"], "5:56")
        self.assertEqual(report["zone"], "America/Toronto")
        self.assertEqual(report["position_source"], "Site plan A")
        self.assertEqual(report["date_source"], "Permit, line 2")
        self.assertEqual(report["minutes"], 15)
        self.assertEqual(report["method"], "NOAA fractional year, UTC v1")
        early, late = report["readings"]
        self.assertEqual(early["utc"], "2026-03-12T09:56:00Z")
        self.assertEqual(late["utc"], "2026-03-12T21:56:00Z")
        self.assertLess(early["high"], -15)
        self.assertGreater(late["low"], 10)
        # pvlib 0.16.2 NREL SPA, geometric elevation and true azimuth.
        for reading, altitude, azimuth in (
            (early, -18.6099, 76.1874),
            (late, 14.0659, 251.6570),
        ):
            self.assertAlmostEqual(reading["elevation"], altitude, delta=0.8)
            self.assertAlmostEqual(reading["azimuth"], azimuth, delta=0.8)

    def test_clock_gaps_repeats_and_midnight_remain_explicit(self):
        autumn = self.readings("1:30", date(2026, 11, 1))
        self.assertEqual(
            [r["utc"] for r in autumn["readings"]],
            ["2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z", "2026-11-01T18:30:00Z"],
        )
        gap, valid = self.readings("2:30", date(2026, 3, 8))["readings"]
        self.assertIn("does not exist", gap["issue"])
        self.assertNotIn("utc", gap)
        self.assertEqual(valid["utc"], "2026-03-08T18:30:00Z")
        midnight, noon = self.readings("12:00", date(2024, 2, 29))["readings"]
        self.assertEqual(midnight["utc"], "2024-02-29T05:00:00Z")
        self.assertEqual(noon["utc"], "2024-02-29T17:00:00Z")

    def test_missing_or_unsupported_inputs_cannot_supply_a_position(self):
        for changes in (
            {"point": None},
            {"day": None},
            {"zone": ""},
            {"zone": "Missing/Zone"},
            {"date_source": "   "},
            {"date_source": ""},
            {"position_source": ""},
        ):
            self.assertFalse(self.readings("5:56", **changes)["readings"])
        for literal in ("5:61", "17:56", "00:30", "5:56 PM", " 5:56"):
            with self.assertRaises(ValueError):
                self.readings(literal)
        with self.assertRaises(ValueError):
            self.readings("5:56", point=(90.1, 0))
        with self.assertRaises(ValueError):
            self.readings("5:56", minutes=1440)
        with self.assertRaises(ValueError):
            position(datetime(2026, 3, 12, 5, 56), TORONTO)

    def test_small_reference_disagreement_can_change_horizon_side(self):
        # NREL SPA at 2026-01-15 22:00Z gives +0.1829 degrees.
        _, dusk = self.readings("5:00", date(2026, 1, 15), minutes=0)["readings"]
        self.assertAlmostEqual(dusk["elevation"], -0.0877, places=3)
        self.assertIn("issue", direction(dusk, 72, "Survey B"))
        low_sun = dusk | {"low": 0.1829, "high": 0.1829}
        self.assertIn("issue", direction(low_sun, 72, "Survey B"))

    def test_shadow_only_with_independent_orientation_and_reliable_light(self):
        early, late = self.readings("5:56")["readings"]
        horizon, _ = self.readings("7:35")["readings"]
        self.assertLess(horizon["low"], 0)
        self.assertGreater(horizon["high"], 0)
        for reading in (early, horizon):
            self.assertIn("issue", direction(reading, 72, "Survey B"))
        for problem in (
            "Indoors",
            "Cloud",
            "Terrain",
            "Reflections",
            "Artificial light",
            "Tilted post",
        ):
            self.assertEqual(direction(late, 72, "Survey B", problem)["issue"], problem)
        for angle, reference in ((72, ""), (None, "Compass"), (361, "Compass")):
            self.assertIn("issue", direction(late, angle, reference))
        clear = direction(late, 72, "Survey B")
        self.assertEqual(clear["orientation"], "Survey B")
        self.assertEqual(clear["observed"], 72)
        self.assertAlmostEqual(clear["shadow"], 71.657, delta=0.8)
        self.assertLess(clear["difference"], 1)
        self.assertGreater(direction(late, 250, "Survey B")["difference"], 170)
        self.assertEqual(
            direction(late | {"azimuth": 179}, 1, "Survey B")["difference"], 2
        )
