"""Offline qualification against the existing point list, without inferring a route."""

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise, product
from math import isfinite
from uuid import UUID, uuid4

from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from core.analysis.errors import AnalysisError
from core.analysis.services import start_run
from core.analysis.source_resolution import resolve_active_inputs
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.tests.testing import EvidenceViewTestMixin
from geo.analysis.deterministic.locations import colocation
from geo.analysis.deterministic.observations import position_kind, selected_observations
from geo.coordinates import distance_m
from geo.models import VehicleLocationEvidence
from geo.tests.test_analysis import source
from text.models import TextEvidence
from vehicle.models import Vehicle

START = datetime(2026, 9, 16, 14, tzinfo=UTC)
END = START + timedelta(hours=2)
PARAMETERS = {"distance_m": 100, "time_window_minutes": 1}
MOVING = (0, 1, 2, 3)
STOPPED = (0, 0, 0, 0)


def track(side, steps, seconds=None):
    """One step is about 334 metres. The two tracks start 11.12 metres apart."""
    if seconds is None:
        seconds = range(0, len(steps) * 300, 300)
    return [
        source(
            side * 1000 + i,
            kind="vehicle-location",
            vehicle_id=UUID(int=side + 1),
            point=(43 + step * 0.003 + side * 0.0001, -79)
            if step is not None
            else None,
            observed_at=START + timedelta(seconds=at),
            source_row=i + 2,
        )
        for i, (step, at) in enumerate(zip(steps, seconds, strict=True))
    ]


def limits(rows):
    # Independent synthetic radial bounds. Pandect has no accuracy field.
    return {s.id: 5 for s in rows}


def match_pairs(sources, points, accuracy):
    """Keep only uniquely timed pairs of sufficiently precise reported positions."""
    excluded = {}
    # Keep each acquisition in the point list. Equal readings count only once.
    histories = defaultdict(list)
    index = {}
    seen = set()
    for s in sources.values():
        key = (
            s.item.vehicle_id,
            s.item.observed_at,
            s.coordinates,
            position_kind(s),
            accuracy.get(s.id),
        )
        if key in seen:
            excluded[s.id] = "Repeated reading"
            continue
        seen.add(key)
        history = histories[s.item.vehicle_id]
        index[s.id] = len(history)
        history.append(s)

    # A second candidate on the clock matters even if its position disagrees.
    window = timedelta(minutes=PARAMETERS["time_window_minutes"])
    possible = Counter()
    for a, b in product(*histories.values()):
        if abs(a.item.observed_at - b.item.observed_at) <= window:
            possible.update((a.id, b.id))
    linked = []
    for entry in points["items"]:
        pair = tuple(entry["source_ids"])
        if not all(key in index for key in pair):
            continue
        a, b = (sources[key] for key in pair)
        if any(possible[key] != 1 for key in pair):
            reason = "Competing samples"
        elif any(s.item.latitude is None for s in (a, b)):
            reason = "Pair includes an estimate"
        elif any(key not in accuracy for key in pair):
            reason = "Accuracy unknown"
        elif (
            distance_m(a.coordinates, b.coordinates) + accuracy[a.id] + accuracy[b.id]
            > PARAMETERS["distance_m"]
        ):
            reason = "Separation uncertain"
        else:
            linked.append(pair)
            continue
        for key in pair:
            excluded[key] = reason
    used = {key for pair in linked for key in pair}
    for key in index.keys() - used:
        excluded.setdefault(key, "No nearby pair")

    return linked, index, excluded


def motion(steps, sources, accuracy, thresholds):
    displacements = [
        (
            distance_m(sources[x].coordinates, sources[y].coordinates),
            accuracy[x] + accuracy[y],
        )
        for x, y in steps
    ]
    if all(
        metres - error >= thresholds["movement_m"] for metres, error in displacements
    ):
        return "Movement"
    if all(
        metres + error <= thresholds["little_change_m"]
        for metres, error in displacements
    ):
        return "Little change"
    return None


def compare(rows, accuracy, *, coverage=None):
    """Evaluate only the selected original readings, never interpolated positions."""
    rows = selected_observations(rows)
    vehicles = {r.item.vehicle_id for r in rows if r.kind == "vehicle-location"}
    if len(vehicles) != 2 or any(
        r.kind != "vehicle-location"
        or not r.item.observed_at
        or not START <= r.item.observed_at < END
        for r in rows
    ):
        raise ValueError("Select two vehicle histories inside the two-hour window.")
    rows.sort(key=lambda r: (r.item.vehicle_id, r.item.observed_at, r.id))
    points = colocation(rows, PARAMETERS)
    sources = {r.id: r for r in rows}
    coverage = coverage or {}
    if (accuracy.keys() | coverage.keys()) - sources.keys():
        raise ValueError("Use only selected observations.")
    if any(isinstance(m, bool) or not isfinite(m) or m < 0 for m in accuracy.values()):
        raise ValueError("Use finite nonnegative error bounds.")
    breaks = []
    result = {
        "version": "shared-motion.v1",
        "window": (START, END),
        "points": points,
        "maximum_gap_seconds": 360,
        "movement_m": 150,
        "little_change_m": 50,
        "sources": sources,
        "accuracy_m": accuracy,
        "coverage": coverage,
        "excluded": {},
        "minimum_pairs": 3,
        "breaks": breaks,
        "intervals": [],
        "outcome": "inconclusive",
    }
    if points["outcome"] != "complete":
        result["outcome"] = points["outcome"]
        return result

    linked, index, result["excluded"] = match_pairs(sources, points, accuracy)
    runs = []
    for before, after in pairwise(linked):
        steps = tuple(zip(before, after, strict=True))
        seconds = tuple(
            (sources[y].item.observed_at - sources[x].item.observed_at).total_seconds()
            for x, y in steps
        )
        boundaries = {
            key: evidence
            for key, evidence in coverage.items()
            for x, y in steps
            if sources[key].item.vehicle_id == sources[x].item.vehicle_id
            and sources[x].item.observed_at
            <= sources[key].item.observed_at
            < sources[y].item.observed_at
        }
        reasons = []
        if boundaries:
            reasons.append("Reported interruption")
        if max(seconds) > result["maximum_gap_seconds"]:
            reasons.append("Long gap")
        if any(index[y] != index[x] + 1 for x, y in steps):
            reasons.append("Intervening sample")
        if not reasons:
            kind = motion(steps, sources, accuracy, result)
            if kind:
                if (
                    not runs
                    or runs[-1]["kind"] != kind
                    or runs[-1]["pairs"][-1] != before
                ):
                    runs.append({"kind": kind, "pairs": [before]})
                runs[-1]["pairs"].append(after)
                continue
            reasons.append("Inconclusive displacement")
        breaks.append(
            {
                "before": before,
                "after": after,
                "reasons": reasons,
                "coverage": boundaries,
                "seconds": seconds,
            }
        )

    for run in runs:
        pairs = run["pairs"]
        if len(pairs) < result["minimum_pairs"]:
            continue
        run["counts"] = tuple(len(set(track)) for track in zip(*pairs, strict=True))
        run["seconds"] = tuple(
            (sources[y].item.observed_at - sources[x].item.observed_at).total_seconds()
            for x, y in zip(pairs[0], pairs[-1], strict=True)
        )
        result["intervals"].append(run)
    if result["intervals"]:
        result["outcome"] = "Intervals for review"
    return result


class MovementIntervalTests(SimpleTestCase):
    def check(self, rows, pairs, expected):
        result = compare(rows, limits(rows))
        self.assertEqual(result["points"]["metrics"]["Candidate pairs"], pairs)
        self.assertEqual(
            [(r["kind"], r["counts"]) for r in result["intervals"]], expected
        )
        return result

    def test_same_pair_counts_different_motion_and_one_crossing(self):
        for steps, kind in ((MOVING, "Movement"), (STOPPED, "Little change")):
            rows = track(0, steps) + track(1, steps)
            result = self.check(rows, 4, [(kind, (4, 4))])
            self.assertEqual(result["intervals"][0]["seconds"], (900, 900))
            for point in result["points"]["items"]:
                self.assertEqual(point["values"]["Distance estimate (m)"], 11.12)
                self.assertEqual(point["values"]["Time difference (seconds)"], 0)
                self.assertEqual(len(point["anchors"]), 2)
            self.assertEqual(compare(rows[::-1], limits(rows)), result)
        self.check(track(0, MOVING) + track(1, (4, 3, 2, 1)), 1, [])
        self.check(track(0, MOVING) + track(1, (10, 11, 12, 13)), 0, [])

    def test_distinct_pairs_and_clock_tolerance(self):
        first = track(0, MOVING)
        expected = [("Movement", (4, 4))]
        uneven = track(1, MOVING, (30, 270, 630, 870))
        result = self.check(first + uneven, 4, expected)
        self.assertEqual(result["intervals"][0]["seconds"], (900, 840))
        self.check(first + track(1, MOVING, (60, 360, 660, 960)), 4, expected)
        self.check(first + track(1, MOVING, (61, 361, 661, 961)), 0, [])
        reused = track(0, (0,)) + track(1, (0, 0, 0), (0, 30, 60))
        self.assertIn(
            "Competing samples", self.check(reused, 3, [])["excluded"].values()
        )
        repeats = track(1, (0, 1, 1, 2, 3), (0, 300, 300, 600, 900))
        result = self.check(first + repeats, 5, expected)
        self.assertIn("Repeated reading", result["excluded"].values())
        contradicted = track(1, (0, 1, 30, 2, 3), (0, 300, 300, 600, 900))
        self.assertIn(
            "Competing samples",
            self.check(first + contradicted, 4, [])["excluded"].values(),
        )

    def test_stop_and_separation_split_the_same_two_histories(self):
        steps = (0, 1, 2, 2, 2, 3, 4)
        moved = ("Movement", (3, 3))
        self.check(
            track(0, steps) + track(1, steps),
            7,
            [moved, ("Little change", (3, 3)), moved],
        )
        apart = track(0, range(7)) + track(1, (0, 1, 2, 30, 4, 5, 6))
        result = self.check(apart, 6, [moved, moved])
        self.assertEqual(result["excluded"][apart[3].id], "No nearby pair")
        self.assertIn("Intervening sample", result["breaks"][0]["reasons"])

    def test_both_a_shared_cutoff_and_one_missing_stream_break_the_span(self):
        times = (0, 300, 600, 4200, 4500, 4800)
        left = track(0, range(6), times)
        cutoff = track(1, range(6), times)
        continuing = track(
            1, (0, 1, 2, 2, 3, 4, 5), (0, 300, 600, 1800, 4200, 4500, 4800)
        )
        for right, evidence in (
            (
                cutoff,
                dict.fromkeys((left[2].id, cutoff[2].id), "Export A ends at 14:10 UTC"),
            ),
            (continuing, {left[2].id: "S7 interrupted, S8 row 5 reports at 14:30 UTC"}),
        ):
            rows = left + right
            result = self.check(rows, 6, [("Movement", (3, 3))] * 2)
            (gap,) = result["breaks"]
            self.assertEqual(gap["seconds"], (3600, 3600))
            self.assertEqual(gap["before"], (left[2].id, right[2].id))
            self.assertEqual(gap["after"], (left[3].id, right[-3].id))
            self.assertIn("Long gap", gap["reasons"])
            marked = compare(rows, limits(rows), coverage=evidence)
            self.assertEqual(marked["breaks"][0]["coverage"], evidence)
            self.assertEqual(marked["intervals"], result["intervals"])

    def test_a_documented_interruption_overrides_close_sample_times(self):
        left = track(0, range(6))
        rows = left + track(1, range(6))
        boundary = {left[2].id: "S7 reports a recording interruption on row 4"}
        result = compare(rows, limits(rows), coverage=boundary)
        self.assertEqual([s["counts"] for s in result["intervals"]], [(3, 3), (3, 3)])
        self.assertEqual(result["breaks"][0]["coverage"], boundary)

    def test_an_unpaired_sample_between_matches_breaks_a_short_span(self):
        right = track(1, (0, 1, 2, 40, 3, 4, 5), (0, 300, 600, 750, 900, 1200, 1500))
        result = self.check(track(0, range(6)) + right, 6, [("Movement", (3, 3))] * 2)
        self.assertIn(right[3].id, result["excluded"])
        self.assertEqual(result["breaks"][0]["reasons"], ["Intervening sample"])

    def test_slow_movement_and_common_position_error(self):
        slow = (0, 0.2, 0.4, 0.6)
        uncertain = self.check(track(0, slow) + track(1, slow), 4, [])
        self.assertEqual(uncertain["outcome"], "inconclusive")
        # Two stationary receivers with the same alternating reporting error.
        drift = (0, 1, 0, 1)
        rows = track(0, drift) + track(1, drift)
        self.check(rows, 4, [("Movement", (4, 4))])
        self.assertFalse(compare(rows, {r.id: 350 for r in rows})["intervals"])

    def test_only_two_selected_vehicles_and_the_requested_time_range(self):
        rows = track(0, MOVING) + track(1, MOVING)
        with self.assertRaises(ValueError):
            compare(rows + track(2, (0,)), {})
        with self.assertRaises(ValueError):
            compare(track(0, (0,), (7200,)) + track(1, MOVING), {})
        with self.assertRaises(ValueError):
            compare(rows, {"unselected": 5})
        with self.assertRaises(ValueError):
            compare(rows, {rows[0].id: -10})

    def test_uncertainty_estimates_and_partial_output(self):
        rows = track(0, MOVING) + track(1, MOVING)
        self.assertFalse(compare(rows, {})["intervals"])
        wide = {row.id: 50 for row in rows}
        self.assertFalse(compare(rows, wide)["intervals"])
        estimates = [
            replace(row, derived_coordinates=point.coordinates)
            for row, point in zip(track(1, (None,) * 4), rows[4:], strict=True)
        ]
        result = self.check(rows[:4] + estimates, 4, [])
        self.assertIn("Pair includes an estimate", result["excluded"].values())
        dense = track(0, [0] * 32, [0] * 32) + track(1, [0] * 32, [0] * 32)
        partial = self.check(dense, 1000, [])
        self.assertEqual(partial["points"]["outcome"], "partial")
        self.assertLess(partial["points"]["metrics"]["Pairs compared"], 1024)


@override_settings(PANDECT_AIRGAP=True)
class RetainedMovementTests(EvidenceViewTestMixin, TestCase):
    def test_replay_and_check_both_originals_before_review(self):
        other = Vehicle.objects.create(case=self.case, model="Second vehicle")
        selections = []
        for side, vehicle in enumerate((self.vehicle, other)):
            for row in track(side, MOVING):
                item = VehicleLocationEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.users["editor"],
                    vehicle=vehicle,
                    title=f"Observation {row.item.source_row}",
                    observed_at=row.item.observed_at,
                    latitude=f"{row.item.latitude:.6f}",
                    longitude=f"{row.item.longitude:.6f}",
                )
                selections.append({"kind": "vehicle-location", "id": str(item.pk)})
        token = uuid4()

        def submit():
            return start_run(
                self.users["editor"],
                self.case.pk,
                "colocation",
                selections,
                parameters=PARAMETERS,
                submission_id=token,
            )

        run, created = submit()
        self.assertTrue(created)
        self.assertEqual(submit(), (run, False))
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        self.assertEqual(process_run(run.pk), "complete")
        self.assertEqual(run.result.data["metrics"]["Candidate pairs"], 4)

        def read():
            case = get_case_for_verified_user(self.users["viewer"].pk, self.case.pk)
            return resolve_active_inputs(run, case)

        rows = read()
        result = compare(rows, limits(rows))
        self.assertEqual(result["intervals"][0]["counts"], (4, 4))
        self.assertEqual(compare(read(), limits(rows)), result)
        self.login("viewer")
        for s in rows:
            self.assertEqual(self.client.get(s.original_url).status_code, 200)
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Recorder log",
            body=f"Recording stopped after SHA-256 {rows[1].item.sha256}.",
        )
        citation = self.url("detail", note)
        interrupted = compare(rows, limits(rows), coverage={rows[1].id: citation})
        source_url = interrupted["breaks"][0]["coverage"][rows[1].id]
        self.assertEqual(self.client.get(source_url).status_code, 200)
        with self.assertRaises(AnalysisError):
            resolve_active_inputs(run, self.other_case)

        run.inputs[0]["sha256"] = "0" * 64
        with self.assertRaisesMessage(AnalysisError, "source_changed"):
            read()
        run.refresh_from_db()
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "vehicle-location",
            rows[0].item.pk,
            archived=True,
        )
        with self.assertRaisesMessage(AnalysisError, "source_archived"):
            read()
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        with self.assertRaises(Http404):
            read()
        self.assertEqual(self.client.get(rows[-1].original_url).status_code, 404)
        self.assertEqual(self.client.get(source_url).status_code, 404)
