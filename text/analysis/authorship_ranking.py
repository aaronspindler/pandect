"""Combine writing-style rankings and check whether their leader is stable."""

from collections import defaultdict
from itertools import groupby
from math import isclose

from text.analysis.authorship_features import METHODS

WEIGHT_CHECKS = ((2, 1, 1), (0, 1, 1), (1, 0, 1), (1, 1, 0))


def _method_ranks(rows):
    start = 0
    while start < len(rows):
        end = start + 1
        while end < len(rows) and isclose(
            rows[start]["distance"], rows[end]["distance"], abs_tol=1e-12, rel_tol=0
        ):
            end += 1
        rank = (start + 1 + end) / 2
        for row in rows[start:end]:
            yield row, rank
        start = end


def _weighted_ranks(scores, weights):
    weighted_methods = [
        (method, weight)
        for method, weight in zip(METHODS, weights, strict=True)
        if weight
    ]
    return {
        person: sum(
            methods[method]["rank"] * weight for method, weight in weighted_methods
        )
        for person, methods in scores.items()
        if all(method in methods for method, _ in weighted_methods)
    }


def _leaders(totals):
    if not totals:
        return []
    best = min(totals.values())
    return sorted(person for person, total in totals.items() if total == best)


def combine_author_ranks(reports):
    """Preserve method scores and rank by their equally weighted ordinal positions."""
    baseline = reports["writing_habits"]
    scores = defaultdict(dict)
    for method in METHODS:
        for row, rank in _method_ranks(reports[method]["ranked"]):
            person = row["person_id"]
            scores[person][method] = {
                "score": round(row["style_match"], 3),
                "rank": rank,
            }

    totals = _weighted_ranks(scores, (1, 1, 1))
    if len(totals) < 2:
        totals.clear()
    combined_ranks = {}
    position = 1
    for _, people in groupby(sorted(totals, key=totals.get), key=totals.get):
        group = list(people)
        combined_ranks.update(dict.fromkeys(group, position))
        position += len(group)

    # The baseline can rank people with too little unmasked text for a pattern
    # vector. Keep their available scores visible below the combined ranking.
    ranked = []
    for row in baseline["ranked"]:
        person = row["person_id"]
        ranked.append(
            row
            | {
                "method_scores": scores[person],
                "combined_rank": combined_ranks.get(person),
                "average_rank": totals[person] / len(METHODS)
                if person in totals
                else None,
            }
        )
    ranked.sort(key=lambda row: (row["combined_rank"] is None, row["combined_rank"]))

    reason = baseline["reason"]
    leaders = _leaders(totals)
    if not totals:
        status = "unavailable"
        if ranked:
            reason = "At least two writers need scores from all three methods."
    elif len(leaders) > 1:
        status = "too_close"
        reason = "Several writers tie for the highest combined rank."
    elif any(
        _leaders(_weighted_ranks(scores, weights)) != leaders
        for weights in WEIGHT_CHECKS
    ):
        status = "too_close"
        reason = "Different method weights change who ranks first or create a tie."
    else:
        status = "closest"
        reason = "The same writer leads across the weighting checks."

    return baseline | {
        "method": "combined_ranks",
        "comparison": {"status": status, "leaders": leaders},
        "ranked": ranked,
        "reason": reason,
        "nearest_id": leaders[0] if len(leaders) == 1 else None,
        "full_sample_tied": len(leaders) > 1,
    }
