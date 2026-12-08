"""Trace full-roster misses on the same questions as the smaller rosters."""

from collections import Counter
from statistics import median

from text.analysis.authorship_features import METHODS


def _first(report):
    return [r for r in report["ranked"] if r["combined_rank"] == 1] if report else []


def _track_small_leads(trials, full_trial, totals):
    donor, size, full = full_trial["donor"], full_trial["size"], full_trial["report"]
    for small, counts in totals.items():
        other = trials[donor, size, small, True]
        before = other["report"]
        if not before or before["comparison"]["leaders"] != [donor]:
            continue
        counts["small_correct"] += 1
        ranked = full["ranked"] if full else []
        rank = next(
            (r["combined_rank"] for r in ranked if r["person_id"] == donor), None
        )
        if rank is None:
            counts["full_donor_unranked"] += 1
            continue
        counts["still_named"] += full["comparison"]["leaders"] == [donor]
        counts["still_unique_first"] += rank == 1 and len(_first(full)) == 1
        counts["new_writer_outranks_donor"] += any(
            r["combined_rank"] is not None
            and r["combined_rank"] < rank
            and r["person_id"] not in other["roster"]
            for r in ranked
        )
        docs = full_trial["documents"]
        reference_sets = [
            {k for k in report["reference_source_ids"] if docs[k].author == donor}
            for report in (before, full)
        ]
        counts["same_donor_references"] += reference_sets[0] == reference_sets[1]


def summarize(searches):
    # The benchmark builds exactly one trial per writer, size, roster and
    # condition. Keep the join private and publish only aggregate counts.
    trials = {
        (s["donor"], s["size"], s["requested_roster"], s["present"]): s
        for s in searches
    }
    if len(trials) != len(searches):
        raise ValueError("Duplicate writer, size, roster and condition.")
    sizes = sorted({s["size"] for s in searches})
    by_size = []
    transitions = {n: Counter() for n in (4, 8)}
    for size in sizes:
        counts = Counter()
        unavailable = Counter()
        reference = Counter()
        gates = Counter()
        ranks = Counter()
        methods = {m: Counter() for m in METHODS}
        words = []
        for (donor, n, roster, present), trial in trials.items():
            if n != size or roster != "all" or not present:
                continue
            _track_small_leads(trials, trial, transitions)
            counts["attempted"] += 1
            absent = trials[donor, size, "all", False]["report"]
            counts["absent_unique_first"] += len(_first(absent)) == 1
            counts["absent_named"] += bool(absent and absent["comparison"]["leaders"])
            report = trial["report"]
            if report is None:
                counts["too_few_originals"] += 1
                continue
            words.append(report["sample_words"])
            profiles = [*report["ranked"], *report["excluded"]]
            row = next(r for r in profiles if r["person_id"] == donor)
            reference["eligible"] += row["available"]
            reference["contributing"] += row["messages"]
            reference["donor_contexts"] += row["conversations"]
            rivals = [r for r in profiles if r is not row]
            reference["rival_profiles"] += len(rivals)
            reference["rival_contexts"] += sum(r["conversations"] for r in rivals)
            if report["comparison"]["status"] == "unavailable":
                unavailable[report["reason"]] += 1
                continue
            counts["rankable"] += 1
            first = _first(report)
            counts["wrong_unique_first"] += len(first) == 1 and first[0] is not row
            rank = row.get("combined_rank")
            if rank is None:
                counts["donor_unranked"] += 1
                continue
            ranks[rank] += 1
            counts["donor_named"] += report["comparison"]["leaders"] == [donor]
            if rank == 1:
                counts["donor_unique_first"] += len(first) == 1
                gates[report["comparison"]["reason_code"]] += 1
            for method in METHODS:
                position = row["method_scores"][method]["rank"]
                methods[method]["unique_first"] += position == 1
                methods[method]["top_three_by_midrank"] += position <= 3
            docs = trial["documents"]
            topics = {docs[k].topic for k in report["sample_source_ids"]}
            matching = {
                docs[k].author
                for k in report["reference_source_ids"]
                if docs[k].topic in topics
            }
            counts["donor_has_same_topic_reference"] += donor in matching
            raw_first = [
                r["person_id"]
                for r in report["ranked"]
                if r["method_scores"].get("character_4gram", {}).get("rank") == 1
            ]
            counts["unique_raw_character_leader"] += bool(raw_first)
            counts["raw_character_leader_has_same_topic_reference"] += bool(
                matching.intersection(raw_first)
            )
        by_size.append(
            {
                "messages": size,
                "counts": counts,
                "unavailable_reasons": unavailable,
                "donor_combined_rank": ranks,
                "donor_first_decisions_including_ties": gates,
                "donor_method_ranks": methods,
                "reference_coverage": reference,
                "sample_words_min_median_max": (
                    [min(words), median(words), max(words)] if words else None
                ),
            }
        )
    return {"by_size": by_size, "small_correct_to_full": transitions}
