"""Evaluate the conversation writer ranking on local, held-out message accounts."""

import argparse
import hashlib
import json
import os
from collections import Counter, defaultdict
from statistics import median
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

SIZES = (1, 2, 4, 8)
MAX_DOCUMENT_VISITS = 100_000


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


def _results(report, donor, counts, ranks):
    if "probability" in report:
        field = (
            "probability_null" if report["probability"] is None else "probability_given"
        )
        counts[field] += 1
    outcome = report["comparison"]
    status = outcome["status"]
    counts[status] += 1
    if status == "unavailable":
        return
    leaders = outcome["leaders"]
    if len(leaders) == 1:
        counts["first_correct" if leaders == [donor] else "first_wrong"] += 1
    else:
        counts["first_tied"] += 1
    if status == "closest":
        counts["stable_correct" if leaders == [donor] else "stable_wrong"] += 1
    for row in report["ranked"]:
        if row["person_id"] == donor and row["combined_rank"] is not None:
            ranks.append(row["combined_rank"])


def evaluate(corpus, seed=1729):
    from core.analysis.operations import OPERATIONS
    from text.analysis import full_writing_score
    from text.analysis.full_writing_search import SCOPE_VERSION
    from text.analysis.pair_corpus import partition, read_examples

    metadata, examples = read_examples(corpus)
    if not all(row.is_message and row.recipient for row in examples):
        raise ValueError(
            "This evaluation requires direct messages with known recipients."
        )
    splits, source_groups = partition(examples, seed)
    rows = splits["test"]
    donors = sorted({row.author for row in rows})
    if 2 * len(rows) * len(donors) * len(SIZES) > MAX_DOCUMENT_VISITS:
        raise ValueError("The held-out corpus exceeds the evaluation limit.")
    snapshots = {r.document.id: _snapshot(r, "reference") for r in rows}
    original_text = {snapshots[r.document.id]["id"]: r.document.text for r in rows}

    def read_originals(case, records, *, saved=False):
        for record in records:
            yield record, original_text[record["id"]]

    trials = []
    # Only the original storage lookup is replaced in this offline process.
    # The worker supplies exclusions, grouping, measurement, ranks and abstentions.
    with patch.object(full_writing_score, "_originals", read_originals):
        for size in SIZES:
            for present in (True, False):
                counts = Counter()
                ranks = []
                for donor in donors:
                    sample, references = trial_inputs(rows, source_groups, donor, size)
                    if not sample:
                        counts["too_few_originals"] += 1
                        continue
                    roster = dict.fromkeys(
                        (w for w in donors if present or w != donor), 0
                    )
                    inputs = [_snapshot(r, "sample") for r in sample]
                    for r in references:
                        if r.author in roster:
                            inputs.append(snapshots[r.document.id])
                            roster[r.author] += 1
                    scope = {
                        "version": SCOPE_VERSION,
                        "sample_count": size,
                        "candidates": roster,
                        "pasted_text": "",
                        "masked_names": [],
                    }
                    report = full_writing_score.score_full_writing(
                        None, scope, inputs, lambda _: None
                    )["full_writing_search"]
                    _results(report, donor, counts, ranks)
                result = {
                    "messages_per_sample": size,
                    "donor_in_roster": present,
                    "attempted": len(donors),
                    "too_few_originals": counts["too_few_originals"],
                    "unavailable": counts["unavailable"],
                    "rankable": counts["closest"] + counts["too_close"],
                    "probability_null": counts["probability_null"],
                    "probability_given": counts["probability_given"],
                }
                if metadata["provenance"] != "synthetic":
                    result.update(
                        first_correct=counts["first_correct"],
                        first_wrong=counts["first_wrong"],
                        first_tied=counts["first_tied"],
                        stable_correct=counts["stable_correct"],
                        stable_wrong=counts["stable_wrong"],
                        too_close=counts["too_close"],
                        donor_ranked=len(ranks),
                        median_donor_rank=median(ranks) if ranks else None,
                    )
                trials.append(result)
    return {
        "corpus": metadata,
        "corpus_sha256": hashlib.sha256(
            json.dumps(corpus, sort_keys=True).encode()
        ).hexdigest(),
        "search_method_version": OPERATIONS["full_writing_search"].version,
        "seed": seed,
        "test_documents": len(rows),
        "test_accounts": len(donors),
        "test_conversations": len({r.conversation for r in rows}),
        "trials": trials,
        "probability": None,
        "reason": "This ranking evaluation supplies no calibrated authorship estimate.",
    }


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus")
    parser.add_argument("--seed", default=1729, type=int)
    args = parser.parse_args()
    try:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
        django.setup()
        from text.analysis.pair_training import load_json

        report = evaluate(load_json(args.corpus, 32 * 1024 * 1024), args.seed)
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
