"""A local reference can qualify an estimate without creating a reported point."""

import json
from hashlib import sha256
from unittest.mock import patch

from django.test import SimpleTestCase

from geo.tests.address_precision import (
    NODES,
    REPORTS,
    WAYS,
    compare,
    render,
    street_review,
)


class AddressPrecisionTests(SimpleTestCase):
    def test_civic_check_keeps_unit_and_location_separate(self):
        first, second, shared, missing = compare()["rows"][:4]
        for number, row in enumerate((first, second), 1):
            self.assertEqual(row["match"], "Unit")
            self.assertEqual(row["recognized"]["Unit"], [str(number)])
            self.assertEqual(row["point"], shared["point"])
            self.assertEqual(row["precision"], "Building or access estimate")
        self.assertNotEqual(
            first["register"]["register_reference"],
            second["register"]["register_reference"],
        )
        self.assertEqual(shared["match"], "Shared building")
        self.assertFalse(shared["register"]["register_postal_code"])
        self.assertFalse(shared["register"]["register_reference"])
        self.assertEqual(missing["unmatched"], ["Unit 9"])
        self.assertEqual(missing["candidates"][0]["granularity"], "house")
        self.assertIsNone(missing["point"])
        self.assertNotIn("retry_query", missing["register"])

    def test_junction_and_segment_require_retained_connections(self):
        rows = compare()["rows"]
        junction, segment, duplicate, partial, overpass, bare, loop, fork = rows[4:]
        self.assertEqual(junction["path"], [(60, 90)])
        self.assertEqual(segment["path"], [(60, 90), (140, 64), (225, 90)])
        self.assertEqual(segment["candidates"][0]["granularity"], "road")
        self.assertTrue(all(r["point"] is None for r in rows[4:]))
        self.assertEqual(duplicate["recognized"]["Union Street"], ["u1", "u2"])
        self.assertEqual(len(duplicate["candidates"]), 2)
        self.assertEqual(partial["unmatched"], ["Fir"])
        self.assertEqual(fork["recognized"]["Park"], ["r1", "r2"])
        self.assertEqual(NODES["C"], NODES["H"])
        for row in (duplicate, partial, overpass, bare, loop, fork):
            self.assertFalse(row["path"], row["literal"])

    def test_incomplete_changed_or_unavailable_references_leave_a_gap(self):
        literal = "Oak Street between Elm and Pine"
        original = street_review(literal, WAYS, NODES)
        clipped = dict(NODES)
        del clipped["C"]
        for ways, nodes in (
            (None, None),
            ({}, {}),
            (WAYS, clipped),
            (WAYS | {"o1": ("Oak Street", "ABCE")}, NODES),
            (WAYS | {"e1": ("Elm", "FBDG")}, NODES),
            (WAYS | {"o1": ("Oak Street", "ABCBDE")}, NODES),
        ):
            with self.subTest(ways=ways):
                self.assertFalse(street_review(literal, ways, nodes)["path"])
        self.assertEqual(original["node_ids"], ["B", "C", "D"])
        for other in (literal + ", Elsewhere", literal + "!", "X" * 201, ""):
            self.assertFalse(street_review(other, WAYS, NODES)["path"])

    def test_changed_geometry_under_the_same_ids_cannot_use_the_saved_version(self):
        for literal, change in (
            ("Oak Street between Elm and Pine", {"o1": ("Oak Street", "ABDE")}),
            ("Oak Street at Bridge", {"b1": ("Bridge", "ICJ")}),
        ):
            with self.subTest(literal=literal):
                self.assertFalse(street_review(literal, WAYS | change, NODES)["path"])
        moved = NODES | {"B": (62, 89)}
        self.assertFalse(street_review("Oak Street at Elm", WAYS, moved)["path"])

    def test_partial_inventory_cannot_make_a_duplicate_look_unique(self):
        for description, missing in (
            ("Union Street between Elm and Pine", "u2"),
            ("Oak Street at Park", "r1"),
        ):
            roads = WAYS.copy()
            del roads[missing]
            result = street_review(description, roads, NODES)
            self.assertFalse(result["path"])
            self.assertIn("incomplete", result["why"])

    def test_offline_comparison_has_exact_sources_and_no_automatic_maps(self):
        with (
            patch("socket.socket.connect", side_effect=AssertionError("network")),
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
        ):
            review = compare()
            saved = json.loads(json.dumps(review))
            page = render(saved)
        self.assertEqual(
            saved["reports_sha256"], sha256(saved["reports"].encode()).hexdigest()
        )
        for index, row in enumerate(saved["rows"], 1):
            self.assertEqual(row["literal"], REPORTS[index - 1])
            self.assertEqual(row["source"], f"reports.txt#L{index}")
            self.assertIn(row["source"], page)
        self.assertEqual(review["baseline_open"], 9)
        self.assertEqual(review["remaining"], 7)
        self.assertEqual((review["false_buildings"], review["false_after"]), (0, 0))
        self.assertEqual(page.count("<svg "), 2)
        self.assertNotIn("<script", page)
        self.assertIn("default-src 'none'", page)
