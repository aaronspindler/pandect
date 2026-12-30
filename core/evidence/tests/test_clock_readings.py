"""A synthetic, reversible clock test. No adjustment of the case chronology."""

import json
import re
from datetime import UTC, datetime
from hashlib import sha256
from unittest import TestCase

# Line numbers are one-based in each independent log. The middle pair is
# deliberately held out of the proposed offset. The case entries are fictional.
LOGS = {
    "camera": [
        "Gate A | 2026-12-13T17:45+00:00",
        "Van 7 | 2026-12-13T17:56+00:00",
        "Gate B | 2026-12-13T18:01+00:00",
        "Gate C | 2026-12-13T18:08+00:00",
    ],
    "controller": [
        "Gate A | 2026-12-13T17:52+00:00",
        "Gate B | 2026-12-13T18:08+00:00",
        "Gate C | 2026-12-13T18:15+00:00",
    ],
    "roster": ["Handover | 2026-12-13T18:00+00:00"],
}
CONFIRMED = ((1, 1), (4, 3), (3, 2))


def _stamp(record):
    label, raw = record.split(" | ")
    if label == "Receipt":
        raise ValueError("Receipt time cannot stand in for the event.")
    if "T" not in raw:
        raise ValueError("A date alone supplies no clock.")
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d[+-]\d\d:\d\d", raw) or raw.endswith(
        "-00:00"
    ):
        raise ValueError("An explicit source offset and minute are required.")
    return label, datetime.fromisoformat(raw).astimezone(UTC)


def _alternative(logs, pairs):
    if len(pairs) < 2:
        raise ValueError("Confirm two different event pairs.")
    camera, controller = logs["camera"], logs["controller"]
    if "Reset" in camera or "Reset" in controller:
        raise ValueError("A reset breaks the constant-offset assumption.")
    if len(pairs) != len(controller):
        raise ValueError("Check the remaining independent test.")
    target = _stamp(camera[1])[1]
    boundary = _stamp(logs["roster"][0])[1]
    readings = {}
    for left, right in pairs:
        if not 1 <= left <= len(camera) or not 1 <= right <= len(controller):
            raise ValueError("Confirm the exact source lines.")
        a, start = _stamp(camera[left - 1])
        b, end = _stamp(controller[right - 1])
        if a != b or a in readings or a == "Van 7":
            raise ValueError("Each pair needs its own confirmed test.")
        readings[a] = (start, end - start)
    (first, offset), (last, second), *checks = readings.values()
    if not first < target < last:
        raise ValueError("The confirmed tests must bracket the event.")
    if offset != second:
        raise ValueError("The offset changed across the event.")
    for moment, difference in checks:
        if not first < moment < last or difference != offset:
            raise ValueError("Independent test disagrees or lies outside the interval.")
    proposed = target + offset
    return {
        "offset_minutes": offset.total_seconds() / 60,
        "proposed_controller_reading": proposed.isoformat(),
        "unresolved_window": [at.isoformat() for at in sorted((target, proposed))],
        "recorded_before_handover": target < boundary,
        "proposed_before_handover": proposed < boundary,
        "independent_tests": len(checks),
    }


def trial(logs=LOGS, confirmed=CONFIRMED):
    review = {
        "method": "Constant difference between two confirmed gate tests v1",
        "reviewer": "Fictional investigator",
        "clock_basis": "As recorded with offset, compared in UTC at minute precision",
        "sources": {
            name: {
                "lines": rows,
                "sha256": sha256("\n".join(rows).encode()).hexdigest(),
            }
            for name, rows in logs.items()
        },
        "camera_target": 2,
        "roster_boundary": 1,
        "confirmed_pairs": [
            {
                "camera": left,
                "controller": right,
                "role": "fit" if i < 2 else "independent check",
            }
            for i, (left, right) in enumerate(confirmed)
        ],
    }
    try:
        review["interpretation"] = _alternative(logs, confirmed)
    except ValueError as error:
        review["withheld"] = str(error)
    return review


class ClockReadingTests(TestCase):
    def test_offset_compared_to_boundary_without_altering_a_source(self):
        before = json.dumps(LOGS)
        result = trial()
        self.assertEqual(json.dumps(LOGS), before)
        self.assertEqual(
            result["interpretation"],
            {
                "offset_minutes": 7,
                "proposed_controller_reading": "2026-12-13T18:03:00+00:00",
                "unresolved_window": [
                    "2026-12-13T17:56:00+00:00",
                    "2026-12-13T18:03:00+00:00",
                ],
                "recorded_before_handover": True,
                "proposed_before_handover": False,
                "independent_tests": 1,
            },
        )
        self.assertIn("17:56", result["sources"]["camera"]["lines"][1])
        two = {**LOGS, "controller": LOGS["controller"][::2]}
        self.assertEqual(
            trial(two, ((1, 1), (4, 2)))["interpretation"]["independent_tests"], 0
        )

    def test_unsupported_offsets_stay_unresolved(self):
        for label, logs, pairs in (
            ("two different", LOGS, CONFIRMED[:1]),
            ("exact source", LOGS, (*CONFIRMED[:2], (0, 2))),
            ("remaining", LOGS, CONFIRMED[:2]),
            ("own confirmed", LOGS, (CONFIRMED[0],) * 3),
            ("bracket", LOGS, CONFIRMED[::-1]),
            (
                "reset",
                {
                    **LOGS,
                    "controller": [
                        LOGS["controller"][0],
                        "Reset",
                        LOGS["controller"][2],
                    ],
                },
                CONFIRMED,
            ),
        ):
            with self.subTest(label=label):
                self.withheld(trial(logs, pairs), label)
        for label, name, line, value in (
            ("offset changed", "controller", 3, "Gate C | 2026-12-13T18:16+00:00"),
            ("Independent test", "controller", 2, "Gate B | 2026-12-13T18:09+00:00"),
            ("Receipt", "controller", 2, "Receipt | 2026-12-13T18:08+00:00"),
            ("explicit", "camera", 2, "Van 7 | 2026-12-13T17:56"),
            ("explicit", "camera", 1, "Gate A | 2026-12-13T17:45-00:00"),
            ("date alone", "camera", 2, "Van 7 | 2026-12-13"),
        ):
            with self.subTest(label=label):
                changed = {**LOGS, name: LOGS[name].copy()}
                changed[name][line - 1] = value
                self.withheld(trial(changed), label)

    def withheld(self, result, label):
        self.assertNotIn("interpretation", result)
        self.assertIn(label, result["withheld"])


if __name__ == "__main__":
    print(json.dumps(trial(), indent=2))
