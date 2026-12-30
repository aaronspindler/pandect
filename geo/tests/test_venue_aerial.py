"""The selected coordinates have their own capture history in each image."""

import hashlib
import io
from unittest.mock import patch

from django.test import SimpleTestCase
from PIL import Image

from geo.tests.venue_aerial import inspect, surveys
from geo.tests.venue_examples import position


class PairedImageryTests(SimpleTestCase):
    def test_different_resolutions_and_origins_share_the_same_ground_extent(self):
        with patch("socket.socket.connect", side_effect=AssertionError("network")):
            first, second = surveys()
        for image, left, scale in ((first, -48, 0.2), (second, -40, 0.1)):
            self.assertEqual(image["world_crs"], "EPSG:4326, longitude then latitude")
            grid = image["coverage_grid"]
            self.assertEqual(grid["origin_lon_lat"], (-79.38, 43.65))
            self.assertEqual(grid["axes"], "east, north in metres")
            self.assertEqual(grid["bounds"], "west, south, east, north")
            self.assertEqual(hashlib.sha256(image["png"]).hexdigest(), image["sha256"])
            with Image.open(io.BytesIO(image["png"])) as raster:
                self.assertEqual(raster.size, (round(96 / scale), round(64 / scale)))
            dx, _, _, dy, lon, lat = map(float, image["world"].splitlines())
            x, y = -left / scale - 0.5, 32 / scale - 0.5
            self.assertAlmostEqual(lat + y * dy, position(0, 0)[0], places=9)
            self.assertAlmostEqual(lon + x * dx, position(0, 0)[1], places=9)
        self.assertNotEqual(first["sha256"], second["sha256"])

    def test_compare_known_windows_separately_from_publication_and_coverage(self):
        first, second = surveys()
        a, b = inspect(first, 0, 0), inspect(second, 0, 0)
        self.assertIn("2024", a)
        self.assertIn("2025", b)
        self.assertNotEqual(b, inspect(second, 24, 0))
        self.assertNotIn(second["published"], b)
        self.assertEqual(inspect(second, 38, 20), "Missing tile")
        self.assertEqual(inspect(second, 38, -20), "Unknown acquisition")
        self.assertEqual(inspect(second, -43, 0), "Outside footprint")
        self.assertEqual(inspect(first, -43, 0), a)
        self.assertEqual(inspect(first, 48, 0), "Outside footprint")
