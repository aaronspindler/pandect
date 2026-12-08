"""Fit the source-only writer model and freeze its search-level operating rules."""

from collections import Counter

import numpy as np

from scripts.evaluate_writer_recovery import (
    FAMILIES,
    _candidate_scores,
    _counts,
    _fit_models,
    _proposal,
    _training_candidates,
)

POLICIES = ("gate", "rerank")


def fit_model(training_by_corpus):
    """Give every source corpus equal mass, divided equally by donor and class."""
    from text.analysis.authorship_features import METHODS

    if len(training_by_corpus) < 2:
        raise ValueError("Multi-corpus fitting requires at least two source datasets.")
    groups = []
    for corpus in sorted(training_by_corpus):
        observations = _training_candidates(
            r for r in training_by_corpus[corpus] if r.present and len(r.features) >= 2
        )
        if not observations:
            raise ValueError(f"No eligible training writers in {corpus}.")
        counts = Counter((donor, label) for donor, label, _ in observations)
        # Every eligible donor supplies its own row and at least one other writer.
        groups.append((observations, counts, len(counts) // 2))

    # Keep the same sum of weights as the single-corpus fit: two per donor.
    mean_donors = sum(n for _, _, n in groups) / len(groups)
    features, labels, weights = [], [], []
    for observations, counts, donor_count in groups:
        for donor, label, vector in observations:
            features.append(vector)
            labels.append(int(label))
            weights.append(mean_donors / (donor_count * counts[donor, label]))
    x = np.asarray(features, dtype=float)
    width = len(METHODS) + len(FAMILIES)
    if x.shape[1:] != (width,):
        raise ValueError("Every training candidate needs all recovery features.")
    return _fit_models(x, labels, weights, (("style", width),))["style"]


def _propose(row, model, policy):
    if policy not in POLICIES:
        raise ValueError(f"Unknown writer decision rule {policy}.")
    if not row.rankable or len(row.features) < 2:
        return None, None
    if policy == "rerank":
        return _proposal(row, model)
    if row.v4 is None or row.v4 not in row.features:
        return None, None
    scores = _candidate_scores(row, model)
    nominee = scores.pop(row.v4)
    signed_gap = nominee - max(scores.values())
    return row.v4, float(nominee + signed_gap)


def calibrate(rows, model, policy):
    """Find the least restrictive strict cutoff meeting both development budgets."""
    _, false, wrong = _counts(rows, [r.v4 for r in rows])
    absent_budget = false // 2
    cutoff = {
        "mode": "none",
        "exclusive_minimum": None,
        "absent_false_budget": absent_budget,
        "present_wrong_budget": wrong,
    }
    if {r.present for r in rows if r.rankable} != {True, False}:
        return cutoff
    absent_errors, present_errors = [], []
    proposed = False
    for row in rows:
        name, score = _propose(row, model, policy)
        if name is None:
            continue
        proposed = True
        if not row.present:
            absent_errors.append(score)
        elif name != row.donor:
            present_errors.append(score)
    if not proposed:
        return cutoff

    # A strict lower bound at the (budget + 1)st strongest error excludes that
    # score and its entire tied group. Higher unseen scores may still pass.
    bounds = [
        sorted(scores, reverse=True)[budget]
        for scores, budget in ((absent_errors, absent_budget), (present_errors, wrong))
        if len(scores) > budget
    ]
    if bounds:
        return cutoff | {"mode": "above", "exclusive_minimum": max(bounds)}
    return cutoff | {"mode": "all"}


def decide(row, model, policy, cutoff):
    name, score = _propose(row, model, policy)
    if name is None or cutoff["mode"] == "none":
        return None
    if cutoff["mode"] == "all" or score > cutoff["exclusive_minimum"]:
        return name
    return None
