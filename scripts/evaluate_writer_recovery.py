"""Test writer lead recovery with thresholds frozen on complete development rosters."""

import argparse
import hashlib
import json
import os
import unicodedata
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from scripts.evaluate_conversation_writer_ranking import _searches
from text.analysis.shared import FUNCTION_WORDS, WORD

VERSION = "writer-recovery-v1"
BASE = "v4"
FAMILIES = (
    "initial_case",
    "terminal_punctuation",
    "punctuation",
    "function_words",
    "word_length",
)
MARKS = ".,!?:;'’\"-…"
VOCAB = {word: i for i, word in enumerate(sorted(FUNCTION_WORDS))}
WIDTHS = (4, 8, len(MARKS) + 2, len(VOCAB) + 1, 5)


def message_counts(body):
    """Count surface habits without retaining content words or identifiers."""
    from text.analysis.writing_copy_index import segments

    counts = [np.zeros(width) for width in WIDTHS]
    parts = list(segments(body))
    words = [w for part in parts for w in WORD.findall(part)]
    if not words:
        return counts
    first = words[0]
    if first.islower():
        case = 0
    elif first.istitle():
        case = 1
    elif first.isupper():
        case = 2
    else:
        case = 3
    counts[0][case] = 1
    tail = "".join(parts).rstrip()
    end = tail[-1]
    mark = {".": 1, "?": 2, "!": 3, ",": 4, "…": 5}.get(end)
    if mark is not None and tail.endswith(end * 2):
        mark = 6
    if mark is None:
        mark = 7 if unicodedata.category(end).startswith("P") else 0
    counts[1][mark] = 1
    counts[2][-1] = len(words)
    for part in parts:
        for char in part:
            if char in MARKS:
                counts[2][MARKS.index(char)] += 1
            elif unicodedata.category(char).startswith("P"):
                counts[2][-2] += 1
    for word in words:
        counts[3][VOCAB.get(word.casefold().replace("’", "'"), -1)] += 1
        counts[4][bisect_left((1, 3, 5, 8), len(word))] += 1
    return counts


def _profile(ids, documents, measure):
    contexts = defaultdict(list)
    for identifier in ids:
        row = documents[identifier]
        contexts[row.conversation, row.recipient].append(measure(identifier))
    groups = []
    for messages in contexts.values():
        # One equivalent uniform observation smooths each distribution. Cap
        # message influence at 30 opportunities per family; average contexts.
        distributions = []
        for family, width in enumerate(WIDTHS):
            counts = np.full(width, 1 / width)
            for message in messages:
                values = message[family]
                counts += values * min(1, 30 / max(1, values.sum()))
            distributions.append(counts / counts.sum())
        groups.append(distributions)
    return [np.sqrt(np.mean(parts, axis=0)) for parts in zip(*groups, strict=True)]


@dataclass
class Search:
    donor: str
    size: int
    present: bool
    v4: str | None
    features: dict
    rankable: bool


def _observations(phase, rows, groups, seed):
    from text.analysis.authorship_features import METHODS

    trials = _searches(phase, rows, groups, ["all"], seed)
    # Each partition owns its source lookup and cached measurements.
    documents = None

    @lru_cache(maxsize=4096)
    def measure(identifier):
        return message_counts(documents[identifier].document.text)

    result = []
    for trial in trials:
        documents = trial["documents"]
        report = trial["report"]
        rankable = bool(report and report["comparison"]["status"] != "unavailable")
        leader = report["nearest_id"] if rankable else None
        features = {}
        if rankable and all(r["combined_rank"] is not None for r in report["ranked"]):
            sample = _profile(report["sample_source_ids"], documents, measure)
            references = defaultdict(list)
            for key in report["reference_source_ids"]:
                references[documents[key].author].append(key)
            for row in report["ranked"]:
                person = row["person_id"]
                reference = _profile(references[person], documents, measure)
                # Histogram affinity is one for identical distributions.
                style = [float(a @ b) for a, b in zip(sample, reference, strict=True)]
                raw = [row["method_scores"][m]["score"] for m in METHODS]
                features[person] = raw + style
        result.append(
            Search(
                trial["donor"],
                trial["size"],
                trial["present"],
                leader,
                features,
                rankable,
            )
        )
    return result


def _training_candidates(rows):
    return [
        (s.donor, p == s.donor, x)
        for s in rows
        if s.donor in s.features
        for p, x in s.features.items()
    ]


def _fit(rows):
    from text.analysis.authorship_features import METHODS

    observations = _training_candidates(rows)
    if not observations:
        return {}
    counts = Counter((a, y) for a, y, _ in observations)
    weights = [1 / counts[a, y] for a, y, _ in observations]
    x = np.array([v for _, _, v in observations])
    y = [int(label) for _, label, _ in observations]
    widths = (("raw", len(METHODS)), ("raw_and_style", x.shape[1]))
    return _fit_models(x, y, weights, widths)


def _fit_models(x, y, weights, widths):
    scaler = StandardScaler().fit(x, sample_weight=weights)
    scaled = scaler.transform(x)
    models = {}
    for variant, width in widths:
        model = LogisticRegression(C=1, max_iter=500, solver="lbfgs").fit(
            scaled[:, :width], y, sample_weight=weights
        )
        # Fold the scaler into the coefficients for inspectable frozen decisions.
        coef = model.coef_[0] / scaler.scale_[:width]
        models[variant] = {
            "coef": coef.tolist(),
            "intercept": float(model.intercept_[0] - scaler.mean_[:width] @ coef),
        }
    return models


def _candidate_scores(row, model):
    coef = model["coef"]
    return {
        p: model["intercept"] + np.dot(x[: len(coef)], coef)
        for p, x in row.features.items()
    }


def _proposal(row, model):
    from text.analysis.authorship_ranking import TIE_TOLERANCE

    if len(row.features) < 2:
        return None, None
    scores = sorted(
        ((score, p) for p, score in _candidate_scores(row, model).items()), reverse=True
    )
    best, person = scores[0]
    gap = best - scores[1][0]
    if gap <= TIE_TOLERANCE:
        return None, None
    return person, float(best + gap)


def _counts(rows, names):
    correct = wrong = false = 0
    for row, name in zip(rows, names, strict=True):
        if name is not None:
            if not row.present:
                false += 1
            elif name == row.donor:
                correct += 1
            else:
                wrong += 1
    return correct, false, wrong


def _choose(rows, models):
    base = _counts(rows, [r.v4 for r in rows])
    winner = (base[0], -base[1], -base[2], 0, 0)
    chosen = BASE
    thresholds = {}
    fields = ("correct", "absent_false", "present_wrong")
    calibration = {BASE: dict(zip(fields, base, strict=True))}
    for i, (variant, model) in enumerate(models.items(), 1):
        ranked = [_proposal(r, model) for r in rows]
        thresholds[variant] = None
        best = None
        # Only observed correct proposals can increase coverage of the donor.
        for t in sorted(
            {
                s
                for r, (p, s) in zip(rows, ranked, strict=True)
                if r.present and p == r.donor
            }
        ):
            names = [p if s is not None and s >= t else None for p, s in ranked]
            c, f, w = _counts(rows, names)
            key = (c, -f, -w, -i, t)
            if f <= base[1] and w <= base[2] and (best is None or key > best):
                best = key
                thresholds[variant] = t
        totals = (best[0], -best[1], -best[2]) if best else (0, 0, 0)
        calibration[variant] = dict(zip(fields, totals, strict=True))
        if best and best > winner:
            winner, chosen = best, variant
    return chosen, thresholds, calibration


def _predict(row, variant, models, thresholds):
    if variant == BASE:
        return row.v4
    name, score = _proposal(row, models[variant])
    threshold = thresholds[variant]
    return (
        name
        if score is not None and threshold is not None and score >= threshold
        else None
    )


def _label(row, name):
    if name is None:
        return "abstain"
    if row.present:
        return "correct" if name == row.donor else "wrong"
    return "false"


def _outcomes(rows, names):
    counts = Counter()
    donors = defaultdict(set)
    writers_before = defaultdict(set)
    writers_after = defaultdict(set)
    for r, name in zip(rows, names, strict=True):
        side = "present" if r.present else "absent"
        before, after = _label(r, r.v4), _label(r, name)
        writers_before[side, before].add(r.donor)
        writers_after[side, after].add(r.donor)
        fields = [f"{side}_attempted", f"{side}_{before}_to_{after}"]
        if r.rankable:
            fields.append(f"{side}_rankable")
        if before == after == "false" and r.v4 != name:
            fields.append("absent_false_changed_candidate")
        for key in fields:
            counts[key] += 1
            donors[key].add(r.donor)
    correct, absent, wrong = _counts(rows, names)
    old_correct, old_absent, old_wrong = _counts(rows, [r.v4 for r in rows])
    return {
        "correct_v4_selected": [old_correct, correct],
        "absent_false_v4_selected": [old_absent, absent],
        "present_wrong_v4_selected": [old_wrong, wrong],
        "transitions": dict(sorted(counts.items())),
        "writers_per_transition": {
            key: len(values) for key, values in sorted(donors.items())
        },
        "unique_writers_v4_selected": {
            f"{side}_{label}": [
                len(writers_before[side, label]),
                len(writers_after[side, label]),
            ]
            for side, label in (
                ("present", "correct"),
                ("present", "wrong"),
                ("absent", "false"),
            )
        },
    }


def _result(rows, names, *, summarize=_outcomes):
    by_size = defaultdict(list)
    for row, name in zip(rows, names, strict=True):
        by_size[row.size].append((row, name))
    return {
        "all_sizes": summarize(rows, names),
        "by_size": {
            str(size): summarize([r for r, _ in pairs], [p for _, p in pairs])
            for size, pairs in sorted(by_size.items())
        },
    }


def _test_roster(rows, groups, seed, chosen, models, thresholds):
    baseline = _observations("test", rows, groups, seed)
    learned = [_predict(r, chosen, models, thresholds) for r in baseline]
    # Change reference availability only. Keep the v4 score and decision rule.
    control = _searches("test", rows, groups, ["all"], seed, two_contexts=True)
    capped = []
    rankable = Counter()
    for r, trial in zip(baseline, control, strict=True):
        if (r.donor, r.size, r.present) != (
            trial["donor"],
            trial["size"],
            trial["present"],
        ):
            raise ValueError(
                "Reference control must compare the same questioned writing and roster."
            )
        report = trial["report"]
        capped.append(report["nearest_id"] if report else None)
        if report and report["comparison"]["status"] != "unavailable":
            rankable["present" if r.present else "absent"] += 1
    return {
        **_result(baseline, learned),
        "secondary_frozen_rules": {
            variant: _result(
                baseline, [_predict(r, variant, models, thresholds) for r in baseline]
            )
            for variant in models
            if variant != chosen
        },
        "two_reference_contexts": {
            **_result(baseline, capped),
            "rankable_after_cap": dict(rankable),
        },
    }


def _verify_confirmation(cohorts, n):
    """Disallow shared source identities across the original and every fresh cohort."""
    from text.analysis.pair_corpus import MAX_DOCUMENTS
    from text.analysis.pair_linguistics import copy_groups

    seen = [set() for _ in range(3)]
    owners, docs = [], []
    for i, rows in enumerate(cohorts):
        keys = [
            {r.author for r in rows},
            {r.conversation for r in rows},
            {r.document.id for r in rows},
        ]
        if i and len(keys[0]) != n:
            raise ValueError(
                "Confirmation writer count must match the original test roster."
            )
        for label, identifiers, prior in zip(
            ("writers", "conversations", "document IDs"), keys, seen, strict=True
        ):
            if not prior.isdisjoint(identifiers):
                raise ValueError(f"Confirmation overlaps {label}.")
            prior.update(identifiers)
        owners.extend([i] * len(rows))
        docs.extend(r.document for r in rows)
        if len(docs) > 2 * MAX_DOCUMENTS:
            raise ValueError(
                "Confirmation and source corpus exceed the combined copy-audit limit."
            )
    groups = copy_groups(docs)
    if any(owner != owners[group] for owner, group in zip(owners, groups, strict=True)):
        raise ValueError("Confirmation overlaps copy-linked passages.")


def _digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def _read(corpus):
    from text.analysis.pair_corpus import read_examples

    meta, examples = read_examples(corpus)
    if not all(r.is_message and r.recipient for r in examples):
        raise ValueError("Supply direct messages with known recipients.")
    return meta, examples


def evaluate(corpus, confirmations=(), *, seed=1729):
    from text.analysis.authorship_features import METHODS
    from text.analysis.pair_corpus import partition

    metadata, examples = _read(corpus)
    splits, groups = partition(examples, seed)
    n = len({r.author for r in splits["test"]})
    fresh = [_read(c) for c in confirmations]
    if fresh:
        _verify_confirmation([examples, *(rows for _, rows in fresh)], n)
        if any(meta["provenance"] == "synthetic" for meta, _ in fresh):
            raise ValueError("Synthetic confirmation provides no performance evidence.")
    result = {
        "protocol": VERSION,
        "seed": seed,
        "corpus_sha256": _digest(corpus),
        "population": metadata["population"],
        "provenance": metadata["provenance"],
        "full_roster_present": n,
        "full_roster_absent": n - 1,
        "features": (*METHODS, *FAMILIES),
        "split_documents": {phase: len(rows) for phase, rows in splits.items()},
        "split_accounts": {
            phase: len({r.author for r in rows}) for phase, rows in splits.items()
        },
        "probability": None,
    }
    if metadata["provenance"] == "synthetic":
        return result | {
            "reason": "Synthetic labels do not supply a performance estimate."
        }
    train = _observations("training", splits["training"], groups, seed)
    models = _fit(train)
    dev = _observations("calibration", splits["calibration"], groups, seed)
    chosen, thresholds, calibration = _choose(dev, models)
    policy = {
        "version": VERSION,
        "selected": chosen,
        "models": models,
        "thresholds": thresholds,
    }
    # No predictions on test or confirmation searches exist before policy selection.
    result.update(policy=policy, policy_sha256=_digest(policy), development=calibration)
    result["original_test"] = _test_roster(
        splits["test"], groups, seed, chosen, models, thresholds
    )
    result["confirmation"] = []
    for corpus_item, (meta, rows) in zip(confirmations, fresh, strict=True):
        _, fresh_groups = partition(rows, seed)
        result["confirmation"].append(
            {
                "corpus_sha256": _digest(corpus_item),
                "version": meta["version"],
                "documents": len(rows),
                "writers": n,
                **_test_roster(rows, fresh_groups, seed, chosen, models, thresholds),
            }
        )
    return result


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus")
    parser.add_argument(
        "--confirmation",
        action="append",
        default=[],
        help="Independent full-roster manifest, scored using the original frozen rule.",
    )
    parser.add_argument("--seed", type=int, default=1729)
    args = parser.parse_args()
    try:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
        django.setup()
        from text.analysis.pair_training import load_json

        corpus = load_json(args.corpus, 32 * 1024 * 1024)
        fresh = [load_json(path, 32 * 1024 * 1024) for path in args.confirmation]
        print(
            json.dumps(
                evaluate(corpus, fresh, seed=args.seed), indent=2, allow_nan=False
            )
        )
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
