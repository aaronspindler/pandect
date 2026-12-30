"""Verify that both handoffs keep credit, qualified claims and distinct sources."""

import json
from unittest.mock import patch

from django.test import SimpleTestCase

from geo.tests.event_conditions import exercise
from geo.tests.hourly_weather import CREDIT, LICENCE


class ConditionsStudyTests(SimpleTestCase):
    def test_offline_review_and_export_keep_the_inputs_and_limits(self):
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
            patch("socket.socket.connect", side_effect=AssertionError("network")),
        ):
            html = exercise()
            data = json.loads(exercise(as_json=True))
        clock = data["clock"]
        self.assertEqual(clock["literal"], "5:56")
        self.assertEqual(len(clock["readings"]), 2)
        self.assertNotIn("chosen", clock)
        self.assertIn("issue", data["unoriented"])
        self.assertIn("issue", data["early"])
        self.assertAlmostEqual(data["late"]["shadow"], 71.2, delta=0.1)
        station = data["weather"]
        self.assertEqual(station["credit"], CREDIT)
        self.assertIn(station["notice"], html)
        self.assertEqual(station["chosen"]["has_hourly_data"], "N")
        self.assertIn("Hourly flag N", html)
        self.assertEqual(station["licence"], LICENCE)
        self.assertEqual(station["nearest"], ["6049443.2024.1.1.7"])
        for row in station["hours"]:
            self.assertIn(row["retrieved"], html)
            self.assertIn(row["id"], html)
            self.assertIn(row["request"].replace("&", "&amp;"), html)
        for text in (
            CREDIT,
            LICENCE,
            clock["position_source"],
            clock["date_source"],
            clock["method"],
            "05:56",
            "17:56",
            "09:56:00Z",
            "21:56:00Z",
            "Unknown",
            "0 mm",
            "Inconclusive",
            "default-src 'none'",
        ):
            self.assertIn(text, html)
        self.assertNotRegex(html, r"(?i)<(?:link|script|iframe|img)\b|(?:src|href)=")
