"""Combine writing-style rankings and check whether their leader is stable."""

from collections import defaultdict
from itertools import groupby
from math import isclose

from text.analysis.authorship_features import METHODS

WEIGHT_CHECKS = ((2, 1, 1), (0, 1, 1), (1, 0, 1), (1, 1, 0))
TIE_TOLERANCE = 1e-12


def _method_ranks(rows):
    start = 0
    while start < len(rows):
        end = start + 1
        while end < len(rows) and isclose(
            rows[start]["distance"],
            rows[end]["distance"],
            abs_tol=TIE_TOLERANCE,
            rel_tol=0,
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
        rows = reports[method]["ranked"]
        for index, (row, rank) in enumerate(_method_ranks(rows)):
            person = row["person_id"]
            gap = None
            if len(rows) >= 2:
                best_other = rows[1 if index == 0 else 0]
                gap = row["style_match"] - best_other["style_match"]
            scores[person][method] = {
                "score": row["style_match"],
                "rank": rank,
                "gap": gap,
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
    weight_stable = len(leaders) == 1 and all(
        _leaders(_weighted_ranks(scores, weights)) == leaders
        for weights in WEIGHT_CHECKS
    )
    if not totals:
        status = "unavailable"
        reason_code = "insufficient"
        if ranked:
            reason = "At least two writers need scores from all three methods."
    elif len(leaders) > 1:
        status = "too_close"
        reason_code = "rank_tie"
        reason = "Several writers tie for the highest combined rank."
    elif not weight_stable:
        status = "too_close"
        reason_code = "weight_sensitive"
        reason = "Different method weights change who ranks first or create a tie."
    elif any(entry["rank"] != 1 for entry in scores[leaders[0]].values()):
        status = "too_close"
        reason_code = "method_disagreement"
        reason = "The three methods do not rank the same writer uniquely first."
    else:
        status = "closest"
        reason_code = "unanimous"
        reason = "All three methods rank the same writer uniquely first."

    return baseline | {
        "method": "combined_ranks",
        "comparison": {
            "status": status,
            "leaders": leaders if status == "closest" else [],
            "weight_stable": weight_stable,
            "reason_code": reason_code,
        },
        "ranked": ranked,
        "reason": reason,
        "nearest_id": leaders[0] if status == "closest" else None,
        "full_sample_tied": len(leaders) > 1,
    }
