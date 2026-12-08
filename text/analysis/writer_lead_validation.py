"""Offline, search-level comparison of outsider scores and candidate margins."""

import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from statistics import mean, median

from text.analysis.authorship_features import METHODS
from text.analysis.pair_linguistics import prepare_document
from text.analysis.pair_methods import (
    MAX_BUNDLE_DOCS,
    PairScorer,
    default_character_model,
)

# All features point toward closer resemblance. The two PPM features form one
# family so directionality does not give the compression model an extra vote.
FAMILIES = ((0, 1, 2), (3, 4), (5,))
VARIANTS = {
    "background_margin": 1,
    "background_margin_ppm": 2,
    "background_margin_ppm_style": 3,
    "background_margin_ppm_style_context": 3,
}
MIN_BACKGROUND_DYADS = 5


@dataclass(frozen=True)
class Match:
    genres: tuple
    words: tuple
    values: tuple


class Passages:
    """Cache repeated bounded comparisons within one author-disjoint partition."""

    def __init__(self):
        documents = self.documents = {}
        scorer = PairScorer(default_character_model())

        @lru_cache(maxsize=256)
        def prepare(key):
            # Corpus-only annotations may identify a topic or sender. Case
            # inspection can apply only the ordinary source-format exclusions.
            return scorer.prepare(prepare_document(key, documents[key].text))

        @lru_cache(maxsize=32_768)
        def compare(left, right):
            scores = scorer.compare(prepare(left), prepare(right))
            return scores["ppm_a_to_b"], scores["ppm_b_to_a"], scores["style_distance"]

        self.compare = compare

    def measurements(self, examples, left, right):
        if not left or not right:
            return (None, None, None)
        if max(len(left), len(right)) > MAX_BUNDLE_DOCS:
            raise ValueError("Inspection exceeds the passage comparison limit.")
        for key in (*left, *right):
            self.documents[key] = examples[key].document
        # The production inspection selects one representative per copy group.
        # Retain the pair method's median-by-direction aggregation.
        pairs = [self.compare(a, b) for a in left for b in right]
        ab = [a for a, _, _ in pairs if a is not None]
        ba = [b for _, b, _ in pairs if b is not None]
        distances = [s for _, _, s in pairs if s is not None]
        average = difference = None
        if ab and ba:
            forward, reverse = median(ab), median(ba)
            average = -(forward + reverse) / 2
            difference = -abs(forward - reverse)
        return average, difference, -median(distances) if distances else None


def _matches(trial, passages):
    report = trial["report"]
    if not report or report["comparison"]["status"] == "unavailable":
        return {}
    examples = trial["documents"]
    sample_genres = tuple(
        sorted({examples[k].genre for k in report["sample_source_ids"]})
    )
    reference_genres = defaultdict(set)
    for key in report["reference_source_ids"]:
        example = examples[key]
        reference_genres[example.author].add(example.genre)
    matches = {}
    for row in report["ranked"]:
        if row["combined_rank"] is None:
            continue
        person = row["person_id"]
        raw = tuple(row["method_scores"][k]["score"] for k in METHODS)
        pair = passages.measurements(
            examples, report["inspection_sample_ids"], row["inspection_ids"]
        )
        matches[person] = Match(
            (sample_genres, tuple(sorted(reference_genres[person]))),
            (report["sample_words"], row["words"]),
            raw + pair,
        )
    return matches


def _background(training):
    pool = defaultdict(list)
    passages = Passages()
    for trial in training:
        for candidate, match in _matches(trial, passages).items():
            donor = trial["donor"]
            if candidate != donor:
                dyad = tuple(sorted((donor, candidate)))
                pool[match.genres].append((dyad, match))
    return pool


def _matched_values(pool, candidate):
    """Use one length-matched score per unordered different-writer training dyad."""
    nearest = {}
    for dyad, other in pool.get(candidate.genres, ()):
        gaps = [
            abs(math.log2(a / b))
            for a, b in zip(candidate.words, other.words, strict=True)
        ]
        if max(gaps) <= 1 and (dyad not in nearest or sum(gaps) < nearest[dyad][0]):
            nearest[dyad] = sum(gaps), other.values
    if len(nearest) < MIN_BACKGROUND_DYADS:
        return []
    return [
        sorted(v for v in column if v is not None)
        for column in zip(*(values for _, values in nearest.values()), strict=True)
    ]


def _percentile(distribution, value):
    return (bisect_left(distribution, value) + bisect_right(distribution, value)) / (
        2 * len(distribution)
    )


def _strengths(matches, pool):
    """Compare a candidate and its strongest rival against the same outsiders."""
    output = {}
    for person, match in matches.items():
        background = _matched_values(pool, match)
        if not background:
            return {}
        signals = []
        for index, (absolute, dist) in enumerate(
            zip(match.values, background, strict=True)
        ):
            rivals = [r.values[index] for k, r in matches.items() if k != person]
            if absolute is None or len(dist) < MIN_BACKGROUND_DYADS or None in rivals:
                signals.append(None)
                continue
            # Equivalently, apply the CDF to the raw leader score and to
            # (score - raw margin). This preserves each method's own units.
            strength = _percentile(dist, absolute)
            signals.append(strength + (strength - _percentile(dist, max(rivals))))
        families = []
        for family in FAMILIES:
            values = [signals[i] for i in family]
            families.append(None if None in values else mean(values))
        output[person] = families
    return output


def _context_supports(report, person):
    comparison = report["comparison"]
    check = comparison.get("reference_omissions", {})
    tested = check.get("tested_contexts", 0)
    return (
        comparison["leaders"] == [person]
        and tested >= 2
        and tested == check.get("total_contexts") == check.get("retained")
    )


def _searches(trials, pool):
    passages = Passages()
    for trial in trials:
        report = trial["report"]
        matches = _matches(trial, passages)
        strengths = _strengths(matches, pool) if len(matches) >= 2 else {}
        previous = None
        if matches and report["comparison"]["weight_stable"]:
            previous = next(
                row["person_id"]
                for row in report["ranked"]
                if row["combined_rank"] == 1
            )
        for variant, count in VARIANTS.items():
            candidate = score = None
            if strengths and all(None not in f[:count] for f in strengths.values()):
                ranks = sorted(
                    ((mean(f[:count]), p) for p, f in strengths.items()), reverse=True
                )
                (best, p), (second, _), *_ = ranks
                if not math.isclose(best, second, rel_tol=0, abs_tol=1e-12) and (
                    not variant.endswith("_context") or _context_supports(report, p)
                ):
                    candidate, score = p, best
            yield {
                "variant": variant,
                "requested_roster": trial["requested_roster"],
                "size": trial["size"],
                "present": trial["present"],
                "donor": trial["donor"],
                "rankable": bool(matches),
                "v3": previous,
                "person": candidate,
                "score": score,
            }


def _threshold(searches, budget):
    """Maximize correct development leads under the absent-search error budget."""
    absent = [s for s in searches if not s["present"] and s["rankable"]]
    false_scores = sorted(
        (s["score"] for s in absent if s["score"] is not None), reverse=True
    )
    correct = [
        s["score"] for s in searches if s["present"] and s["person"] == s["donor"]
    ]
    if not false_scores or not correct:
        return None
    allowed = math.floor(budget * len(absent))
    floor = false_scores[allowed] if allowed < len(false_scores) else -math.inf
    # A whole tied group enters or stays out at its common threshold.
    feasible = [value for value in correct if value > floor]
    return min(feasible, default=None)


def _accepted(row, threshold):
    return (
        threshold is not None and row["score"] is not None and row["score"] >= threshold
    )


def _counts(rows, threshold):
    named = [s for s in rows if _accepted(s, threshold)]
    correct = [s for s in named if s["present"] and s["person"] == s["donor"]]
    prior = sum(s["present"] and s["v3"] == s["donor"] for s in rows)
    retained = sum(s["v3"] == s["donor"] for s in correct)
    return {
        "attempted": len(rows),
        "rankable": sum(s["rankable"] for s in rows),
        "scored": sum(s["score"] is not None for s in rows),
        "named": len(named),
        "correct": len(correct),
        "wrong": len(named) - len(correct),
        "abstained": len(rows) - len(named),
        "v3_correct": prior,
        "correct_retained": retained,
        "correct_lost": prior - retained,
        "correct_new": len(correct) - retained,
    }


def evaluate_challengers(training, calibration, test, *, false_lead_budget=0.05):
    """Freeze outsider distributions and thresholds before evaluating test searches."""
    if not 0 <= false_lead_budget < 1:
        raise ValueError(
            "Choose a false-lead budget from zero up to, but excluding, one."
        )
    # All three rosters, including absent donors, must belong to disjoint author
    # partitions. The corpus partitioner also groups conversations and copies.
    seen = set()

    def disjoint(trials):
        writers = set()
        for trial in trials:
            roster = set(trial["roster"]) | {trial["donor"]}
            if seen.intersection(roster):
                raise ValueError("Challenger partitions share writers.")
            writers.update(roster)
            yield trial
        seen.update(writers)

    pool = _background(disjoint(training))
    development = defaultdict(list)
    for row in _searches(disjoint(calibration), pool):
        development[row["requested_roster"], row["variant"]].append(row)
    thresholds = {}
    calibration_rows = []
    for key, rows in development.items():
        threshold = thresholds[key] = _threshold(rows, false_lead_budget)
        absent = [s for s in rows if not s["present"]]
        counts = _counts(absent, threshold)
        calibration_rows.append(
            {
                "requested_roster": key[0],
                "variant": key[1],
                "threshold": threshold,
                "absent_attempted": counts["attempted"],
                "absent_rankable": counts["rankable"],
                "absent_scored": counts["scored"],
                "absent_named": counts["named"],
            }
        )
    held_out = defaultdict(list)
    for row in _searches(disjoint(test), pool):
        held_out[
            row["requested_roster"], row["variant"], row["size"], row["present"]
        ].append(row)
    return {
        "variants": list(VARIANTS),
        "false_lead_budget": false_lead_budget,
        "matching": {
            "word_length_ratio": [0.5, 2],
            "minimum_different_writer_dyads": MIN_BACKGROUND_DYADS,
            "genre": "identical contributing query and reference genre sets",
        },
        "development_budget_denominator": (
            "rankable absent searches per roster protocol, pooled across sample sizes"
        ),
        "calibration": calibration_rows,
        "test": [
            {
                "requested_roster": roster,
                "variant": variant,
                "messages_per_sample": size,
                "donor_in_roster": present,
                **_counts(rows, thresholds.get((roster, variant))),
            }
            for (roster, variant, size, present), rows in held_out.items()
        ],
    }
