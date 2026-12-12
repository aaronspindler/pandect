"""Evaluate the conversation writer ranking on local, held-out message accounts."""

import argparse
import hashlib
import json
import os
from collections import Counter, defaultdict
from dataclasses import replace
from itertools import groupby
from statistics import median
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

SIZES = (1, 2, 4, 8)
MAX_DOCUMENT_VISITS = 350_000


def trial_inputs(rows, source_groups, donor, size):
    """Select a donor's busiest conversation before inspecting any style scores."""
    from text.analysis.shared import spread_indices

    conversations = defaultdict(list)
    for row in rows:
        if row.author == donor:
            conversations[row.conversation, row.recipient].append(row)
    context = min(conversations, key=lambda key: (-len(conversations[key]), key))
    messages = sorted(conversations[context], key=lambda row: row.document.id)
    if len(messages) < size:
        return [], []
    sample = [messages[i] for i in spread_indices(len(messages), size)]
    # The partition links entire conversations and copies, including connections
    # through messages that were not selected as a questioned sample.
    dyad = {donor, sample[0].recipient}
    disputed = {
        source_groups[r.document.id] for r in rows if {r.author, r.recipient} == dyad
    }
    references = [r for r in rows if source_groups[r.document.id] not in disputed]
    return sample, references


def _snapshot(row, role):
    return {
        "id": str(uuid5(NAMESPACE_URL, row.document.id)),
        "kind": "text-message",
        "writer": "questioned" if role == "sample" else row.author,
        "context": ["direct", *sorted((row.author, row.recipient))],
        "writing_type": "Messages",
        "attribution": "recorded",
        "writing_role": role,
    }


def _rosters(donors, donor, requested, seed):
    """Pair equal-sized rosters by replacing the donor with one held-out writer."""
    if requested == "all":
        return donors, tuple(other for other in donors if other != donor)
    if not 2 <= requested < len(donors):
        raise ValueError(
            "A fixed roster needs at least two candidates and a spare outsider."
        )

    def order(other):
        return hashlib.sha256(json.dumps([seed, donor, other]).encode()).digest()

    others = sorted((other for other in donors if other != donor), key=order)
    return tuple(sorted((*others[: requested - 1], donor))), tuple(
        sorted(others[:requested])
    )


def _two_contexts(rows, seed):
    """Keep up to two entire reference conversations per writer, blind to scores."""
    contexts = defaultdict(set)
    for row in rows:
        contexts[row.author].add((row.conversation, row.recipient))

    def order(context):
        return hashlib.sha256(json.dumps([seed, *context]).encode()).digest()

    retained = {
        author: set(sorted(available, key=order)[:2])
        for author, available in contexts.items()
    }
    return [r for r in rows if (r.conversation, r.recipient) in retained[r.author]]


def _searches(phase, rows, source_groups, requests, seed, *, two_contexts=False):
    from text.analysis import full_writing_score
    from text.analysis.full_writing_search import SCOPE_VERSION

    donors = tuple(sorted({row.author for row in rows}))
    snapshots = {row.document.id: _snapshot(row, "reference") for row in rows}
    documents = {snapshots[r.document.id]["id"]: r for r in rows}

    def read_originals(case, records, *, saved=False):
        for record in records:
            yield record, documents[record["id"]].document.text

    visits = 0
    for requested in requests:
        for size in SIZES:
            for donor in donors:
                sample, available = trial_inputs(rows, source_groups, donor, size)
                if two_contexts:
                    available = _two_contexts(available, seed)
                present_roster, absent_roster = _rosters(donors, donor, requested, seed)
                conditions = [(True, present_roster)]
                if phase != "training":
                    conditions.append((False, absent_roster))
                for present, roster in conditions:
                    references = [r for r in available if r.author in roster]
                    report = None
                    if sample:
                        visits += len(references) + len(sample)
                        if visits > MAX_DOCUMENT_VISITS:
                            raise ValueError(
                                "Requested rosters exceed the evaluation limit."
                            )
                        inputs = [_snapshot(r, "sample") for r in sample]
                        inputs.extend(snapshots[r.document.id] for r in references)
                        counts = Counter(r.author for r in references)
                        scope = {
                            "version": SCOPE_VERSION,
                            "sample_count": size,
                            "candidates": {w: counts[w] for w in roster},
                            "pasted_text": "",
                            "masked_names": [],
                        }
                        # Keep this substitution confined to the scorer call, even
                        # when a caller stops consuming the generator early.
                        with patch.object(
                            full_writing_score, "reopen_writing_sources", read_originals
                        ):
                            report = full_writing_score.score_full_writing(
                                None, scope, inputs, lambda _: None
                            )["full_writing_search"]
                    yield dict(
                        donor=donor,
                        present=present,
                        size=size,
                        requested_roster=requested,
                        roster=roster,
                        documents=documents,
                        report=report,
                    )


def _results(report, donor, counts, ranks):
    if report is None:
        counts["too_few_originals"] += 1
        return
    counts[
        "probability_null" if report["probability"] is None else "probability_given"
    ] += 1
    comparison = report["comparison"]
    counts[comparison["status"]] += 1
    if comparison["status"] == "unavailable":
        return
    first = [row["person_id"] for row in report["ranked"] if row["combined_rank"] == 1]
    if len(first) == 1:
        counts["first_correct" if first == [donor] else "first_wrong"] += 1
    else:
        counts["first_tied"] += 1
    prior = first[0] if comparison["weight_stable"] else None
    current = comparison["leaders"][0] if comparison["status"] == "closest" else None
    if prior is not None:
        counts["stable_correct" if prior == donor else "stable_wrong"] += 1
    if current is not None:
        counts["named_correct" if current == donor else "named_wrong"] += 1
    if prior == donor:
        counts["correct_retained" if current == donor else "correct_lost"] += 1
    elif current == donor:
        counts["correct_new"] += 1
    ranks.extend(
        row["combined_rank"]
        for row in report["ranked"]
        if row["person_id"] == donor and row["combined_rank"] is not None
    )


def _context_counts(search, counts):
    report = search["report"]
    if not report or report["comparison"]["status"] == "unavailable":
        return
    documents = search["documents"]
    sample = [documents[k] for k in report["sample_source_ids"]]
    ranked = {
        r["person_id"] for r in report["ranked"] if r["combined_rank"] is not None
    }
    topics = {r.topic for r in sample}
    events = {r.event for r in sample if r.event}
    peers_same_topic = set()
    peers_same_event = set()
    cross_topic_donor = False
    for identifier in report["reference_source_ids"]:
        ref = documents[identifier]
        if ref.author not in ranked:
            continue
        if ref.author == search["donor"]:
            cross_topic_donor |= ref.topic not in topics
        else:
            if ref.topic in topics:
                peers_same_topic.add(ref.author)
            if ref.event in events:
                peers_same_event.add(ref.author)
    current = report["comparison"]["leaders"]
    counts["rankable_with_other_writer_same_topic"] += bool(peers_same_topic)
    counts["named_wrong_writer_shares_topic"] += bool(
        peers_same_topic.intersection(current)
    )
    counts["rankable_with_other_writer_same_event"] += bool(peers_same_event)
    counts["named_wrong_writer_shares_event"] += bool(
        peers_same_event.intersection(current)
    )
    counts["rankable_with_donor_cross_topic_reference"] += cross_topic_donor


def _summarize(searches, publish):
    # Each row has at most one query per donor. Sizes, rosters, and repeated
    # present/absent searches share writers and must never be pooled as iid.
    from scipy.stats import binomtest

    rows = []

    def key(search):
        return search["requested_roster"], search["size"], search["present"]

    for (requested, size, present), group in groupby(
        sorted(
            searches,
            key=lambda s: (str(s["requested_roster"]), s["size"], s["present"]),
        ),
        key=key,
    ):
        counts = Counter()
        context_counts = Counter()
        ranks = []
        attempted = roster_size = 0
        for search in group:
            attempted += 1
            roster_size = len(search["roster"])
            _results(search["report"], search["donor"], counts, ranks)
            if publish:
                _context_counts(search, context_counts)
        rankable = counts["closest"] + counts["too_close"]
        row = dict(
            requested_roster=requested,
            roster_size=roster_size,
            messages_per_sample=size,
            donor_in_roster=present,
            attempted=attempted,
            rankable=rankable,
            too_few_originals=counts["too_few_originals"],
            unavailable=counts["unavailable"],
            probability_null=counts["probability_null"],
            probability_given=counts["probability_given"],
        )
        if publish:
            row["context_coverage"] = dict(context_counts)
            for k in (
                "first_correct",
                "first_wrong",
                "first_tied",
                "stable_correct",
                "stable_wrong",
                "named_correct",
                "named_wrong",
                "correct_retained",
                "correct_lost",
                "correct_new",
                "too_close",
            ):
                row[k] = counts[k]
            row.update(
                donor_ranked=len(ranks),
                median_donor_rank=median(ranks) if ranks else None,
                old_abstained=attempted
                - counts["stable_correct"]
                - counts["stable_wrong"],
                new_abstained=attempted
                - counts["named_correct"]
                - counts["named_wrong"],
            )
            # Conditional on this roster design and treating query writers as
            # independent; no bound pooled over related search conditions.
            if not present:
                row["absent_false_lead_95pct_interval"] = {
                    label: list(
                        binomtest(counts[k], attempted).proportion_ci(method="exact")
                    )
                    for label, k in (("old", "stable_wrong"), ("new", "named_wrong"))
                }
        rows.append(row)
    return rows


def _writer_outcomes(searches):
    """Count each query writer once across the four related message sizes."""
    by_writer = defaultdict(Counter)
    for search in searches:
        key = search["requested_roster"], search["present"], search["donor"]
        _results(search["report"], search["donor"], by_writer[key], [])
    groups = defaultdict(Counter)
    for (requested, present, _), counts in by_writer.items():
        group = groups[requested, present]
        group["writers"] += 1
        for field in (
            "stable_correct",
            "named_correct",
            "correct_retained",
            "stable_wrong",
            "named_wrong",
        ):
            group[f"writers_with_{field}"] += bool(counts[field])
        group["writers_avoiding_all_former_wrong_leads"] += bool(
            counts["stable_wrong"] and not counts["named_wrong"]
        )
        group["writers_with_new_wrong_leads_only"] += bool(
            counts["named_wrong"] and not counts["stable_wrong"]
        )
    return [
        dict(requested_roster=k[0], donor_in_roster=k[1], **v)
        for k, v in groups.items()
    ]


def evaluate(corpus, seed=1729, *, roster_sizes=(), challengers=False):
    from core.analysis.operations import OPERATIONS
    from text.analysis.pair_corpus import partition, read_examples

    metadata, examples = read_examples(corpus)
    # This diagnostic needs independent support for both event labels.
    documented = {
        r["id"].strip()
        for r in corpus["documents"]
        if isinstance(r.get("event_reference"), str) and r["event_reference"].strip()
    }
    examples = [
        replace(r, event=None) if r.event and r.document.id not in documented else r
        for r in examples
    ]
    if not all(row.is_message and row.recipient for row in examples):
        raise ValueError(
            "This evaluation requires direct messages with known recipients."
        )
    splits, source_groups = partition(examples, seed)
    requests = ["all", *dict.fromkeys(roster_sizes)]
    test = list(_searches("test", splits["test"], source_groups, requests, seed))
    publish = metadata["provenance"] != "synthetic"
    result = {
        "corpus": metadata,
        "corpus_sha256": hashlib.sha256(
            json.dumps(corpus, sort_keys=True).encode()
        ).hexdigest(),
        "search_method_version": OPERATIONS["full_writing_search"].version,
        "seed": seed,
        "split_accounts": {
            phase: len({r.author for r in rows}) for phase, rows in splits.items()
        },
        "test_documents": len(splits["test"]),
        "test_accounts": len({r.author for r in splits["test"]}),
        "test_conversations": len({r.conversation for r in splits["test"]}),
        "trials": _summarize(test, publish),
        "probability": None,
        "reason": "This ranking evaluation supplies no calibrated authorship estimate.",
    }
    if challengers and publish:
        from text.analysis.writer_lead_validation import evaluate_challengers

        n = result["split_accounts"]["training"]
        training_sizes = ["all"] if n <= 8 else [8]
        train = _searches(
            "training", splits["training"], source_groups, training_sizes, seed
        )
        calibration = _searches(
            "calibration", splits["calibration"], source_groups, requests, seed
        )
        result["challengers"] = evaluate_challengers(
            train, calibration, test, false_lead_budget=0.05
        )
    if publish:
        result["writer_outcomes"] = _writer_outcomes(test)
        if {4, 8}.issubset(requests):
            from scripts.diagnose_writer_ranking import summarize

            result["full_roster_diagnosis"] = summarize(test)
    return result


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus")
    parser.add_argument("--seed", default=1729, type=int)
    parser.add_argument(
        "--roster-sizes",
        type=int,
        nargs="+",
        default=(),
        metavar="N",
        help="Also compare paired present/absent rosters of each fixed size.",
    )
    parser.add_argument(
        "--challengers",
        action="store_true",
        help="Test candidate rules at a 5%% development false-lead limit.",
    )
    args = parser.parse_args()
    try:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
        django.setup()
        from text.analysis.pair_training import load_json

        report = evaluate(
            load_json(args.corpus, 32 * 1024 * 1024),
            args.seed,
            roster_sizes=args.roster_sizes,
            challengers=args.challengers,
        )
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
