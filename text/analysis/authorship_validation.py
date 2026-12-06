"""Compare full-history methods on confirmed writing without publishing text."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice
from math import isclose

from text.analysis.authorship_features import (
    METHODS,
    MIN_DISTINCT,
    WriterProfile,
    WritingAggregate,
    WritingMeasurer,
    fingerprint,
    rank_authors,
)
from text.analysis.shared import spread_indices
from text.analysis.writing_match import CLEAR_GAP

DEFAULT_COUNTS = (6, 25, 100)
TIME_EMBARGO = timedelta(days=1)
TEST_WINDOW = timedelta(days=7)
SCENARIOS = ("held_out_context", "later_in_context", "held_out_source_type")
MODES = ("author_present", "author_absent")
MEASURES = (
    "attempted",
    "too_few_originals",
    "insufficient_sample",
    "insufficient_reference",
    "rankable",
    "nearest_correct",
    "nearest_wrong",
    "nearest_tied",
    "correct_leads",
    "false_leads",
    "inconclusive",
)


@dataclass(frozen=True)
class WritingExample:
    """A case-local original whose author has already been confirmed."""

    writer: object
    context: object
    source_type: str
    occurred_at: datetime | None
    body: str


@dataclass(slots=True)
class _Measured:
    writer: str
    context: object
    source_type: str
    time: datetime | None
    words: int
    distinct: tuple
    counts: tuple
    patterns: dict
    signature: bytes
    copy_keys: set

    def add_to(self, group):
        group.add_counts(self.words, self.distinct, self.counts, self.patterns)


def _measure(examples, names):
    """Keep bounded-pattern measurements and digests, then reject shared copies."""
    measurer = WritingMeasurer(names)
    by_context = defaultdict(list)
    owners, shared = {}, set()
    unidentified = originals = 0
    roster = set()
    for original in examples:
        originals += 1
        writer = str(original.writer)
        roster.add(writer)
        if original.context is None:
            unidentified += 1
            continue
        measured = measurer.measure(original.body)
        signature = fingerprint(measured.tokens) if measured.tokens else b""
        match_keys = {fingerprint(words) for words in measured.copy_keys}
        if signature:
            match_keys.add(signature)
        for key in match_keys:
            origin = (writer, original.context)
            if owners.setdefault(key, origin) != origin:
                shared.add(key)
        distinct = tuple(
            fingerprint((word,))
            for word in islice(dict.fromkeys(measured.tokens), MIN_DISTINCT)
        )
        by_context[original.context].append(
            _Measured(
                writer,
                original.context,
                original.source_type,
                original.occurred_at,
                len(measured.tokens),
                distinct,
                measured.counts,
                measured.character_counts,
                signature,
                match_keys,
            )
        )
    copied = usable = 0
    for rows in by_context.values():
        rows.sort(key=lambda row: (row.time is None, row.time))
        seen = set()
        for row in rows:
            if not row.words:
                continue
            key = (row.writer, row.signature)
            if key in seen or not row.copy_keys.isdisjoint(shared):
                copied += 1
                row.words = 0
                row.patterns.clear()
            else:
                usable += 1
                seen.add(key)
            row.copy_keys.clear()
    return (
        by_context,
        roster,
        {
            "confirmed_originals": originals,
            "unidentified_context_originals": unidentified,
            "copied_originals": copied,
            "usable_originals": usable,
            "confirmed_contexts": len(by_context),
            "confirmed_writers": len(roster),
        },
    )


def _groups(rows):
    grouped = defaultdict(WritingAggregate)
    for row in rows:
        row.add_to(grouped[row.writer, row.context, row.source_type])
    return grouped


def _profiles(groups, roster):
    profiles = {writer: WriterProfile() for writer in sorted(roster)}
    for (writer, _, _), group in groups:
        profiles[writer].add_group(group)
    return profiles


def _trial(sample, count, profiles, writer, outcomes, word_ranges):
    if len(sample) < count:
        for by_method in outcomes.values():
            for values in by_method.values():
                values["attempted"] += 1
                values["too_few_originals"] += 1
        return
    query = WritingAggregate()
    for index in spread_indices(len(sample), count):
        sample[index].add_to(query)
    word_ranges.append(query.words)
    for method in METHODS:
        ranked = rank_authors(query, profiles, method=method)["ranked"]
        for mode, by_method in outcomes.items():
            _record(query, ranked, writer, mode, by_method[method])


def _record(query, ranked, writer, mode, outcomes):
    outcomes["attempted"] += 1
    if not query.adequate:
        outcomes["insufficient_sample"] += 1
        return
    present = mode == "author_present"
    ids = {row["person_id"] for row in ranked}
    candidates = ranked if present else [r for r in ranked if r["person_id"] != writer]
    if not candidates or (present and writer not in ids):
        outcomes["insufficient_reference"] += 1
        return
    outcomes["rankable"] += 1
    first = candidates[0]
    nearest = first["person_id"] == writer
    if len(candidates) > 1 and isclose(
        first["distance"], candidates[1]["distance"], abs_tol=1e-12, rel_tol=0
    ):
        outcomes["nearest_tied"] += 1
    else:
        outcomes["nearest_correct" if nearest else "nearest_wrong"] += 1
    # The one-point separation used by the existing comparator is a fixed
    # diagnostic here. Track the resulting false leads without treating this
    # relative margin as independent evidence of an absolute fit.
    if len(candidates) < 2 or candidates[1]["distance"] - first["distance"] < CLEAR_GAP:
        outcomes["inconclusive"] += 1
        return
    outcomes["correct_leads" if nearest else "false_leads"] += 1


def _samples(rows):
    writers = defaultdict(list)
    for row in rows:
        writers[row.writer, row.source_type].append(row)
    return writers


def _held_out(by_context, groups, roster, *, other_type=False):
    for context, rows in by_context.items():
        profiles_by_type = {}
        for (writer, source_type), sample in _samples(rows).items():
            if source_type not in profiles_by_type:
                profiles_by_type[source_type] = _profiles(
                    (
                        (key, group)
                        for key, group in groups.items()
                        if key[1] != context
                        and (
                            key[2] != source_type
                            if other_type
                            else key[2] == source_type
                        )
                    ),
                    roster,
                )
            yield writer, source_type, sample, profiles_by_type[source_type]


def _later_in_context(by_context, roster):
    for rows in by_context.values():
        dated = [row for row in rows if row.time is not None]
        if not dated:
            continue
        earliest, latest = dated[0].time, dated[-1].time
        split = earliest + (latest - earliest) / 2
        after = split + TIME_EMBARGO
        if after > latest:
            continue
        # Restrict references to earlier originals across the whole roster. This
        # prevents knowledge of later language in other channels from leaking
        # into an earlier/later comparison.
        groups = _groups(
            row
            for history in by_context.values()
            for row in history
            if row.time is not None and row.time < split
        )
        test_windows = defaultdict(list)
        for row in dated:
            if row.time >= after:
                test_windows[(row.time - after) // TEST_WINDOW].append(row)
        profiles_by_type = {}
        for window in test_windows.values():
            for (writer, source_type), sample in _samples(window).items():
                if source_type not in profiles_by_type:
                    profiles_by_type[source_type] = _profiles(
                        (
                            (key, value)
                            for key, value in groups.items()
                            if key[2] == source_type
                        ),
                        roster,
                    )
                yield writer, source_type, sample, profiles_by_type[source_type]


def validate_authorship(examples, *, names=(), counts=DEFAULT_COUNTS):
    """Evaluate fixed methods using aggregate-only open-set comparison metrics."""
    counts = tuple(dict.fromkeys(counts))
    if not counts or any(type(n) is not int or n <= 0 for n in counts):
        raise ValueError("Holdout sample sizes must be positive original counts.")
    by_context, roster, inventory = _measure(examples, names)
    groups = _groups(row for history in by_context.values() for row in history)
    types = {key[2] for key in groups}
    trials = {
        "held_out_context": _held_out(by_context, groups, roster),
        "later_in_context": _later_in_context(by_context, roster),
    }
    if len(types) >= 2:
        trials["held_out_source_type"] = _held_out(
            by_context, groups, roster, other_type=True
        )
    outcomes = {}
    words = {}
    for scenario in SCENARIOS:
        by_size = {
            str(size): {
                mode: {method: dict.fromkeys(MEASURES, 0) for method in METHODS}
                for mode in MODES
            }
            for size in counts
        }
        ranges = defaultdict(list)
        for writer, _, sample, profiles in trials.get(scenario, ()):
            for size in counts:
                _trial(sample, size, profiles, writer, by_size[str(size)], ranges[size])
        words[scenario] = {
            str(size): {"min": min(values), "max": max(values)}
            for size, values in ranges.items()
            if values
        }
        outcomes[scenario] = {
            mode: {size: by_mode[mode] for size, by_mode in by_size.items()}
            for mode in MODES
        }
    return {
        "method_version": "full-history-authorship-v1",
        "methods": list(METHODS),
        "sample_sizes": list(counts),
        "inventory": inventory | {"source_types": sorted(types)},
        "outcomes": outcomes,
        "usable_word_ranges": words,
        "diagnostic_lead_margin": CLEAR_GAP,
        "calibration_supported": False,
        "calibration_reason": (
            "This confirmed-writing benchmark tests ranking and false leads. "
            "Calibrated evidence ratios require separate fitting and independent "
            "evaluation for the reported writing conditions."
        ),
    }
