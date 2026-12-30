"""A mapped element, a candidate and an occupant are different claims."""

import hashlib
import json
from dataclasses import replace
from unittest.mock import patch

from django.test import SimpleTestCase

from geo.tests.venue_examples import pair
from geo.tests.venue_history import compare, shortlist
from geo.tests.venue_study import render


class VenueHistoryTests(SimpleTestCase):
    def setUp(self):
        self.before, self.after = pair()

    def test_verify_both_bodies_and_the_case_before_comparing(self):
        for side in (0, 1):
            for fields in ({"raw": b"{}"}, {"sha256": "a" * 64}):
                snapshots = list(pair())
                snapshots[side] = replace(snapshots[side], **fields)
                with self.assertRaises(ValueError):
                    compare(*snapshots)
        with self.assertRaises(ValueError):
            compare(self.before, replace(self.after, case="elsewhere"))

    def test_coverage_wins_over_an_apparent_absence_or_match(self):
        changes = [
            {"requested_as_of": None},
            {"dataset_timestamp": None},
            {"dataset_timestamp": "2020-01-01T00:00:00Z"},
            {"endpoint": "https://maps.example.test/other"},
            {"query": self.after.metadata["query"].replace("500.00", "20.00")},
            {"attribution": ""},
        ]
        for values in changes:
            changed = replace(self.after, metadata=self.after.metadata | values)
            result = compare(self.before, changed)
            self.assertTrue(result["issue"])
            self.assertFalse(result["comparisons"])
        for snapshots in (
            (self.before, replace(self.after, complete=False)),
            (self.after, self.before),
        ):
            self.assertTrue(compare(*snapshots)["issue"])

    def test_same_id_binds_only_the_element_and_keeps_disagreements(self):
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
            patch("socket.socket.connect", side_effect=AssertionError("network")),
        ):
            rows = compare(*pair())["comparisons"]
        renamed = rows["node/11"]["ranked"][0]
        self.assertEqual(renamed["ref"], "node/11")
        self.assertIn("Name changed", renamed["reasons"])
        self.assertIn("Category changed", rows["node/41"]["ranked"][0]["reasons"])
        self.assertIn("Outline changed", rows["way/61"]["ranked"][0]["reasons"])
        moved = rows["node/71"]["ranked"][0]
        self.assertGreater(moved["distance_m"], 25)
        self.assertTrue(moved["same_id"])
        self.assertFalse(rows["node/51"]["id"])
        self.assertFalse(rows["node/101"]["ranked"])

    def test_units_ties_and_possible_parts_survive_ranking(self):
        rows = compare(*pair())["comparisons"]
        better, closer = rows["node/21"]["ranked"]
        self.assertEqual(better["ref"], "node/121")
        self.assertGreater(better["distance_m"], closer["distance_m"])
        self.assertIn("Unit conflicts", closer["reasons"])
        tied = rows["node/31"]["ranked"]
        self.assertEqual([r["rank"] for r in tied], [1, 1])
        self.assertEqual(len(rows["way/81"]["ranked"]), 2)
        self.assertFalse(rows["node/91"]["ranked"])  # True lead outside 25 m.

    def test_changed_content_limits_and_duplicated_references_block_results(self):
        payload = json.loads(self.after.raw)
        row = payload["elements"][0]
        for rows in (
            [row, row],
            [row | {"id": i} for i in range(1, 34)],
            [row | {"type": "relation"}],
        ):
            raw = json.dumps(payload | {"elements": rows}).encode()
            new = replace(self.after, raw=raw, sha256=hashlib.sha256(raw).hexdigest())
            with self.assertRaises(ValueError):
                compare(self.before, new)
        large = self.after.raw.ljust(32769)
        with self.assertRaises(ValueError):
            compare(
                self.before,
                replace(
                    self.after, raw=large, sha256=hashlib.sha256(large).hexdigest()
                ),
            )

    def test_crossing_or_collinear_corners_cannot_look_like_a_rectangle(self):
        payload = json.loads(self.after.raw)
        way = next(r for r in payload["elements"] if r["type"] == "way")
        a, b, c, d, _ = way["geometry"]
        for ring in (
            [a, c, b, d, a],
            [{"lat": 43, "lon": i} for i in (0, 1, 2, 3, 0)],
            [{"lat": i, "lon": -79} for i in (0, 1, 2, 3, 0)],
        ):
            way["geometry"] = ring
            raw = json.dumps(payload).encode()
            with (
                self.subTest(ring=ring),
                self.assertRaisesMessage(ValueError, "Unsupported footprint"),
            ):
                compare(
                    self.before,
                    replace(
                        self.after, raw=raw, sha256=hashlib.sha256(raw).hexdigest()
                    ),
                )

    def test_shortlist_recall_and_unrelated_suggestions(self):
        # Deliberately include both sides of the tie and both possible parts.
        targets = {
            "node/11": {"node/11"},
            "node/21": {"node/121"},
            "node/31": {"node/131", "node/132"},
            "node/41": {"node/41"},
            "node/51": {"way/151"},
            "way/61": {"way/61"},
            "node/71": {"node/71"},
            "way/81": {"way/181", "way/182"},
            "node/91": {"node/191"},
            "node/101": set(),
            "node/111": set(),
        }
        data = compare(*pair())
        self.assertEqual(data["comparisons"].keys(), targets.keys())
        actual = {}
        forced = {}
        for mode in ("id", "ranked", "manual"):
            extras = misses = shown = 0
            wrong = correct = 0
            for key, expected in targets.items():
                choices = data["comparisons"][key]
                refs = {
                    "id": set(choices["id"]),
                    "ranked": {r["ref"] for r in choices["ranked"]},
                    "manual": {r["ref"] for r in data["after"]},
                }[mode]
                extras += len(refs - expected)
                misses += len(expected - refs)
                shown += len(refs)
                if mode == "ranked":
                    proposed = [r["ref"] for r in choices["ranked"] if r["rank"] == 1]
                elif mode == "id":
                    proposed = choices["id"]
                else:
                    # Scripted manual screen, checking all 14 labels for each query.
                    left = next(x for x in data["before"] if x["ref"] == key)
                    proposed = [
                        r["ref"]
                        for r in data["after"]
                        if key == r["ref"]
                        or (
                            all(
                                left[k] == r[k] for k in ("name", "address", "category")
                            )
                            and (not left["unit"] or left["unit"] == r["unit"])
                        )
                    ]
                if len(proposed) == 1:
                    correct += proposed[0] in expected
                    wrong += proposed[0] not in expected
            forced[mode] = (correct, wrong)
            actual[mode] = (shown, extras, misses)
        self.assertEqual(forced, {"id": (4, 0), "ranked": (6, 1), "manual": (7, 0)})
        self.assertEqual(
            actual, {"id": (4, 0, 7), "ranked": (13, 3, 1), "manual": (154, 143, 0)}
        )

    def test_local_review_retains_sources_and_is_independent_of_imagery(self):
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
            patch("socket.socket.connect", side_effect=AssertionError("network")),
            patch(
                "geo.tests.venue_aerial.surveys", side_effect=AssertionError("image")
            ),
        ):
            study = render(imagery=False)
            gaps = render(imagery=False, partial=True)
        self.assertIn('id="compare"', study)
        self.assertNotIn("<img", study)
        self.assertIn("Comparison withheld", gaps)
        self.assertNotIn('id="compare"', gaps)
        for s in pair():
            self.assertIn(s.sha256, study)
            self.assertIn(s.metadata["attribution"], study)
            self.assertIn(s.metadata["requested_as_of"], study)
        self.assertIn("Observation L-17", study)
        self.assertNotRegex(study, r'(?:src|href)="https?:')

    def test_bound_and_disclose_a_tie_at_the_cut(self):
        data = compare(*pair())
        first = data["before"][0]
        later = [first | {"ref": f"node/{i}"} for i in range(100, 105)]
        result = shortlist(first, later)
        self.assertEqual(len(result["ranked"]), 3)
        self.assertEqual(result["omitted"], 2)
        self.assertTrue(result["cut_tie"])
