"""Fit and qualify pairwise verification using three independent author groups."""

import hashlib
import json
import math
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path
from random import Random

import sklearn
from scipy.stats import binomtest
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score, roc_curve
from sklearn.preprocessing import StandardScaler

from text.analysis.pair_corpus import (
    SPLITS,
    different_recipients,
    enough_writing,
    generate_pairs,
    partition,
    read_examples,
    same_event,
)
from text.analysis.pair_linguistics import LINGUISTIC_VERSION, reference_prevalence
from text.analysis.pair_methods import (
    METHOD_VERSION,
    PairScorer,
    fit_character_model,
    summarize_group_pairs,
)

VERSION = "pair-training-v2"
DEFAULT_MAX_FALSE_MATCH_RATE = 0.05
MIN_AUTHORS = 10
MIN_CLASS_PAIRS = 30
MIN_STRATUM_PAIRS = 5
MAX_ARTIFACT_BYTES = 128 * 1024 * 1024
FEATURE_SETS = {
    "character": ("char_cosine",),
    "character_ppm": ("char_cosine", "ppm_mean", "ppm_difference"),
    "character_ppm_style": (
        "char_cosine",
        "ppm_mean",
        "ppm_difference",
        "style_distance",
    ),
}


def load_json(path, limit):
    with Path(path).open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("The JSON file exceeds the allowed size.")
    return json.loads(data)


def load_artifact(path):
    return validate_artifact(load_json(path, MAX_ARTIFACT_BYTES))


def validate_artifact(artifact):
    if (
        not isinstance(artifact, dict)
        or artifact.get("version") != VERSION
        or artifact.get("method_version") != METHOD_VERSION
        or artifact.get("linguistic_version") != LINGUISTIC_VERSION
        or not all(
            isinstance(artifact.get(key), dict)
            for key in ("model", "character_model", "corpus", "evaluation")
        )
    ):
        raise ValueError("Unsupported pair verification artifact or method version.")
    model = artifact["model"]
    sets = list(FEATURE_SETS.values()) + [
        (*FEATURE_SETS["character_ppm_style"], "embedding_cosine")
    ]
    if (
        model.get("features") not in [list(cols) for cols in sets]
        or not isinstance(model.get("coefficients"), list)
        or len(model["coefficients"]) != len(model["features"])
        or not all(
            type(n) in (int, float) and math.isfinite(n)
            for n in [
                *model["coefficients"],
                model.get("intercept"),
                model.get("base_rate"),
            ]
        )
        or not 0 < model["base_rate"] < 1
        or not (
            model.get("threshold") is None
            and model.get("validated") is False
            or type(model.get("threshold")) in (int, float)
            and 0 <= model["threshold"] <= 1
        )
        or type(model.get("max_false_match_rate")) not in (float, int)
        or not 0 < model["max_false_match_rate"] < 1
        or model.get("bundle_size") not in (1, 2, 4, 8)
        or type(model.get("validated")) is not bool
        or not isinstance(model.get("supported_conditions"), list)
    ):
        raise ValueError("Invalid model coefficients, methods or calibration metadata.")
    return artifact


def _band(n):
    if n < 100:
        return "under 100"
    return "100–299" if n < 300 else "300 or more"


def _condition(genres, lengths):
    # Keep counts paired with their own genre when reversing a comparison.
    ordered = sorted(zip(genres, lengths, strict=True))
    return tuple((genre, _band(n)) for genre, n in ordered), [n for _, n in ordered]


def _in_range(lengths, ranges):
    return all(low <= n <= high for n, (low, high) in zip(lengths, ranges, strict=True))


def _observe(scorer, examples, groups, seed, max_pairs, features, bundle_size):
    pairs = generate_pairs(
        examples, groups, seed=seed, max_pairs=max_pairs, bundle_size=bundle_size
    )
    samples = {id(side): side for pair in pairs for side in pair}
    eligible = {key for key, sample in samples.items() if enough_writing(sample)}
    measured = {}
    cache = {}
    rows = []
    for left, right in pairs:
        if id(left) not in eligible or id(right) not in eligible:
            continue
        for doc in (*left.documents, *right.documents):
            if doc.id not in measured:
                measured[doc.id] = scorer.prepare(doc)
        comparisons = []
        for a in left.documents:
            for b in right.documents:
                key = (a.id, b.id)
                if key not in cache:
                    cache[key] = scorer.compare(measured[a.id], measured[b.id])
                comparisons.append(
                    {
                        "a_group": a.id,
                        "b_group": b.id,
                        "included_in_summary": True,
                        "scores": cache[key],
                    }
                )
        values = summarize_group_pairs(comparisons)["scores"]
        if all(
            values.get(k) is not None and math.isfinite(values[k]) for k in features
        ):
            rows.append((left, right, values))
    hard = Counter((a.author == b.author, a.topic == b.topic) for a, b, _ in rows)
    positives = Counter(a.author for a, b, _ in rows if a.author == b.author)
    negatives = Counter(
        tuple(sorted((a.author, b.author))) for a, b, _ in rows if a.author != b.author
    )
    message_pairs = [(a, b) for a, b, _ in rows if a.is_message and b.is_message]
    return rows, {
        "authors": len({e.author for e in examples}),
        "scored_authors": len({e.author for a, b, _ in rows for e in (a, b)}),
        "documents": len(examples),
        "message_documents": sum(e.is_message for e in examples),
        "sampled_pairs": len(pairs),
        "scored_pairs": len(rows),
        "measurement_abstentions": len(pairs) - len(rows),
        "measurement_coverage": len(rows) / len(pairs) if pairs else None,
        "same_author_pairs": positives.total(),
        "different_author_pairs": negatives.total(),
        "positive_authors": len(positives),
        "maximum_pairs_per_positive_author": max(positives.values(), default=0),
        "negative_dyads": len(negatives),
        "maximum_pairs_per_negative_dyad": max(negatives.values(), default=0),
        "same_author_cross_topic": hard[True, False],
        "different_author_same_topic": hard[False, True],
        "different_author_shared_event": sum(
            a.author != b.author and same_event(a, b) for a, b in message_pairs
        ),
        "same_author_different_recipient": sum(
            a.author == b.author and different_recipients(a, b)
            for a, b in message_pairs
        ),
    }


def _has_hard_pairs(coverage):
    return bool(
        coverage["same_author_cross_topic"] and coverage["different_author_same_topic"]
    )


def _labels(rows):
    return [int(a.author == b.author) for a, b, _ in rows]


def _design(rows, features):
    return [[values[k] for k in features] for _, _, values in rows]


def _fit(rows, features):
    labels = _labels(rows)
    scale = StandardScaler()
    design = scale.fit_transform(_design(rows, features))
    classifier = LogisticRegression(C=1.0, max_iter=500).fit(design, labels)
    weights = classifier.coef_[0] / scale.scale_
    return {
        "features": list(features),
        "coefficients": weights.tolist(),
        "intercept": float(classifier.intercept_[0] - weights @ scale.mean_),
    }


def _select_threshold(labels, predictions, maximum):
    # Freeze the most sensitive admissible operating point. A threshold with
    # zero observed matches is an abstention, never a zero false-match claim.
    fpr, tpr, thresholds = roc_curve(labels, predictions, drop_intermediate=False)
    candidates = [
        (t, -f, x)
        for f, t, x in zip(fpr, tpr, thresholds, strict=True)
        if t > 0 and f <= maximum
    ]
    return float(max(candidates)[2]) if candidates else None


def _calibrate(model, development, maximum, bundle_size):
    logits = [[_logit(model, values)] for _, _, values in development]
    labels = _labels(development)
    calibration = LogisticRegression(C=1.0, max_iter=500).fit(logits, labels)
    slope = float(calibration.coef_[0, 0])
    fitted = {
        **model,
        "coefficients": [slope * w for w in model["coefficients"]],
        "intercept": float(calibration.intercept_[0]) + slope * model["intercept"],
        "base_rate": sum(labels) / len(labels),
        "max_false_match_rate": maximum,
        "bundle_size": bundle_size,
    }
    probabilities = [_sigmoid(_logit(fitted, values)) for _, _, values in development]
    return fitted | {"threshold": _select_threshold(labels, probabilities, maximum)}


def _select_methods(examples, seed, max_pairs, embedding, feature_sets, bundle_size):
    """Refit vocabulary, standardization and classifier inside each training fold."""
    try:
        folds, groups = partition(examples, seed, folds=True)
    except ValueError:
        return {}, [], "Too few independent author components for development folds."
    errors = defaultdict(list)
    diagnostics = []
    for index, (fit_name, validation_name) in enumerate(
        (("fold_a", "fold_b"), ("fold_b", "fold_a"))
    ):
        fit_examples, held = folds[fit_name], folds[validation_name]
        try:
            vocabulary = fit_character_model([e.document for e in fit_examples])
        except ValueError:
            return (
                {},
                diagnostics,
                "A development fold has no usable training character vocabulary.",
            )
        scorer = PairScorer(vocabulary, embedding=embedding)
        features = tuple(feature_sets.values())[-1]
        observed = [
            _observe(scorer, ex, groups, seed + i, max_pairs, features, bundle_size)
            for i, ex in enumerate((fit_examples, held), 2 * index)
        ]
        diagnostics.append({"fit": observed[0][1], "validation": observed[1][1]})
        if not all(_has_hard_pairs(cov) for _, cov in observed):
            return (
                {},
                diagnostics,
                "A development fold lacks scoreable cross-topic positives "
                "or same-topic negatives.",
            )
        if any(
            min(c["same_author_pairs"], c["different_author_pairs"]) < MIN_STRATUM_PAIRS
            or min(c["positive_authors"], c["negative_dyads"]) < 2
            for _, c in observed
        ):
            return (
                {},
                diagnostics,
                (
                    "A development fold needs five scoreable pairs per class and "
                    "at least two positive writers and negative writer dyads."
                ),
            )
        fit_rows, eval_rows = observed[0][0], observed[1][0]
        labels = _labels(eval_rows)
        for key, columns in feature_sets.items():
            model = _fit(fit_rows, columns)
            probs = [_sigmoid(_logit(model, v)) for _, _, v in eval_rows]
            errors[key].append(float(brier_score_loss(labels, probs)))
    return {k: sum(v) / len(v) for k, v in errors.items()}, diagnostics, None


def _sigmoid(value):
    if value >= 0:
        return 1 / (1 + math.exp(-value))
    odds = math.exp(value)
    return odds / (1 + odds)


def _logit(model, values):
    return model["intercept"] + math.fsum(
        values[name] * weight
        for name, weight in zip(model["features"], model["coefficients"], strict=True)
    )


def _metrics(labels, probabilities, threshold, base_rate):
    positive = sum(labels)
    negative = len(labels) - positive
    matched = [threshold is not None and p >= threshold for p in probabilities]
    false_matches = sum(y == 0 and m for y, m in zip(labels, matched, strict=True))
    true_matches = sum(y == 1 and m for y, m in zip(labels, matched, strict=True))
    bins = defaultdict(list)
    for y, p in zip(labels, probabilities, strict=True):
        bins[min(4, int(5 * p))].append((y, p))
    return {
        "same_author_pairs": positive,
        "different_author_pairs": negative,
        "roc_auc": float(roc_auc_score(labels, probabilities))
        if positive and negative
        else None,
        "brier": float(brier_score_loss(labels, probabilities)) if labels else None,
        "constant_prior_brier": sum((y - base_rate) ** 2 for y in labels) / len(labels)
        if labels
        else None,
        "threshold": threshold,
        "false_matches": false_matches if threshold is not None else None,
        "true_matches": true_matches if threshold is not None else None,
        "sensitivity": true_matches / positive
        if positive and threshold is not None
        else None,
        "false_match_rate": false_matches / negative
        if negative and threshold is not None
        else None,
        "calibration_curve": [
            {
                "lower": i / 5,
                "upper": (i + 1) / 5,
                "pairs": len(group),
                "mean_probability": sum(p for _, p in group) / len(group),
                "observed_same_author_fraction": sum(y for y, _ in group) / len(group),
            }
            for i, group in sorted(bins.items())
        ],
    }


def _breakdowns(rows, model):
    probabilities = [_sigmoid(_logit(model, values)) for _, _, values in rows]
    labels = _labels(rows)

    def metrics(indices):
        return _metrics(
            [labels[i] for i in indices],
            [probabilities[i] for i in indices],
            model["threshold"],
            model["base_rate"],
        )

    lengths = defaultdict(list)
    genres = defaultdict(list)
    contexts = defaultdict(list)
    for i, (a, b, _) in enumerate(rows):
        lengths[_band(min(a.words, b.words))].append(i)
        genres[tuple(sorted((a.genre, b.genre)))].append(i)
        contexts["same_topic" if a.topic == b.topic else "different_topic"].append(i)
        if same_event(a, b):
            contexts["known_shared_event"].append(i)
        if different_recipients(a, b):
            contexts["different_recipient"].append(i)
    return metrics(range(len(rows))) | {
        "by_shorter_sample_words": {k: metrics(v) for k, v in lengths.items()},
        "by_context": {k: metrics(v) for k, v in contexts.items()},
        "by_genre_pair": [
            dict(genres=list(k), **metrics(v)) for k, v in sorted(genres.items())
        ],
    }


def _strata(rows, model):
    groups = defaultdict(list)
    for left, right, values in rows:
        key, lengths = _condition((left.genre, right.genre), (left.words, right.words))
        groups[key].append(
            (int(left.author == right.author), lengths, _sigmoid(_logit(model, values)))
        )
    return groups


def _sufficient_skill(group, model):
    labels = [y for y, _, _ in group]
    if min(labels.count(1), labels.count(0)) < MIN_STRATUM_PAIRS:
        return False
    scores = _metrics(
        labels, [p for _, _, p in group], model["threshold"], model["base_rate"]
    )
    return scores["roc_auc"] > 0.5 and scores["brier"] < scores["constant_prior_brier"]


def _development_scope(rows, model):
    conditions = []
    for key, group in sorted(_strata(rows, model).items()):
        if _sufficient_skill(group, model):
            sizes = [lengths for _, lengths, _ in group]
            conditions.append(
                {
                    "condition": [list(s) for s in key],
                    "word_ranges": [
                        [min(pos), max(pos)] for pos in zip(*sizes, strict=True)
                    ],
                }
            )
    return conditions


def _within_scope(left, right, conditions):
    key, lengths = _condition((left.genre, right.genre), (left.words, right.words))
    return any(
        tuple(tuple(c) for c in row["condition"]) == key
        and _in_range(lengths, row["word_ranges"])
        for row in conditions
    )


def _writer_audit(rows, model, seed):
    """Choose at most one trial per writer per class before inspecting predictions."""
    order = list(rows)
    Random(seed).shuffle(order)
    seen_writers = {0: set(), 1: set()}
    seen_sources = {0: set(), 1: set()}
    trials = Counter()
    matches = Counter()
    for a, b, values in order:
        label = int(a.author == b.author)
        writers = {a.author, b.author}
        sources = a.groups | b.groups
        if writers & seen_writers[label] or sources & seen_sources[label]:
            continue
        seen_writers[label].update(writers)
        seen_sources[label].update(sources)
        trials[label] += 1
        if (
            model["threshold"] is not None
            and _sigmoid(_logit(model, values)) >= model["threshold"]
        ):
            matches[label] += 1

    def rate(label):
        n, k = trials[label], matches[label]
        active = n > 0 and model["threshold"] is not None
        interval = (
            binomtest(k, n, alternative="greater" if label else "less").proportion_ci(
                confidence_level=0.95, method="exact"
            )
            if active
            else None
        )
        return {
            "trials": n,
            "matches": k if active else None,
            "rate": k / n if active else None,
            ("lower_95" if label else "upper_95"): (
                (interval.low if label else interval.high) if interval else None
            ),
        }

    return {"false_match": rate(0), "sensitivity": rate(1)}


def _qualify(
    model,
    conditions,
    test,
    coverage,
    scores,
    provenance,
    cv_issue,
    audit,
    message_audit,
):
    reason = None
    if provenance == "synthetic":
        reason = "The corpus is synthetic."
    elif provenance != "verified":
        reason = (
            "The corpus contains attributed writing without independently verified "
            "writer labels."
        )
    elif cv_issue:
        reason = cv_issue
    elif any(not _has_hard_pairs(c) for c in coverage.values()):
        reason = (
            "A partition lacks scoreable same-topic negatives or cross-topic positives."
        )
    elif any(
        coverage[k]["scored_authors"] < MIN_AUTHORS
        or min(coverage[k]["same_author_pairs"], coverage[k]["different_author_pairs"])
        < MIN_CLASS_PAIRS
        for k in ("calibration", "test")
    ):
        reason = (
            "Too few independent authors or labeled pairs in calibration "
            "or final evaluation."
        )
    elif model["threshold"] is None:
        reason = (
            "No calibration threshold met the false-match target with "
            "positive sensitivity."
        )
    elif (
        scores["roc_auc"] is None
        or scores["roc_auc"] <= 0.5
        or scores["brier"] is None
        or scores["brier"] >= scores["constant_prior_brier"]
    ):
        reason = (
            "The selected model failed the held-out ranking or Brier skill criterion."
        )
    elif not conditions:
        reason = "No comparable genre and text-length stratum qualified in calibration."
    elif any(c["message_documents"] for c in coverage.values()) and any(
        min(c["different_author_shared_event"], c["same_author_different_recipient"])
        < (1 if split == "training" else MIN_STRATUM_PAIRS)
        for split, c in coverage.items()
    ):
        reason = (
            "Message validation needs known same-event negatives and "
            "different-recipient positives in each split, including five of each "
            "in calibration and test."
        )
    else:
        # The joint deployment scope was fixed in calibration. A failing cell
        # withholds the whole model; final labels cannot select a smaller scope.
        groups = _strata(test, model)
        for row in conditions:
            key = tuple(tuple(c) for c in row["condition"])
            tested = [
                item for item in groups[key] if _in_range(item[1], row["word_ranges"])
            ]
            if not _sufficient_skill(tested, model):
                reason = "Held-out testing did not qualify the full prespecified scope."
                break
            measured = _metrics(
                [x[0] for x in tested],
                [x[2] for x in tested],
                model["threshold"],
                model["base_rate"],
            )
            if measured["false_match_rate"] > model["max_false_match_rate"]:
                reason = (
                    "A prespecified held-out condition exceeded the false-match target."
                )
                break
        upper = audit["false_match"]["upper_95"]
        if reason is None and (
            upper is None
            or upper > model["max_false_match_rate"]
            or not audit["sensitivity"]["matches"]
        ):
            reason = (
                "Writer-disjoint held-out trials did not establish the false-match "
                "target and positive sensitivity in the prespecified scope."
            )
        if reason is None and message_audit is not None:
            upper = message_audit["false_match"]["upper_95"]
            if (
                upper is None
                or upper > model["max_false_match_rate"]
                or not message_audit["sensitivity"]["matches"]
            ):
                reason = (
                    "Independent same-event negatives and different-recipient "
                    "positives did not establish the operating point within "
                    "the message scope."
                )
    return {
        "validated": reason is None,
        "reason": reason,
        "supported_conditions": conditions,
    }


class InsufficientCorpus(ValueError):
    """The split or its measured classes cannot support a fitted artifact."""

    def __init__(self, reason, evaluation):
        super().__init__(reason)
        self.evaluation = evaluation


def train_verifier(
    corpus,
    *,
    seed=1729,
    max_pairs=200,
    embedding=None,
    max_false_match_rate=DEFAULT_MAX_FALSE_MATCH_RATE,
    bundle_size=1,
):
    if (
        type(max_false_match_rate) not in (int, float)
        or not 0 < max_false_match_rate < 1
    ):
        raise ValueError(
            "Choose a maximum false-match rate strictly between zero and one."
        )
    metadata, examples = read_examples(corpus)
    report_performance = metadata["provenance"] != "synthetic"
    evaluation = {
        "split_seed": seed,
        "max_pairs_per_split": max_pairs,
        "bundle_size": bundle_size,
        "max_false_match_rate": max_false_match_rate,
        "selection_rule": (
            "Lowest mean Brier score on two author-exclusive folds within "
            "training. Ties favor simpler methods."
        ),
        "threshold_rule": (
            "Maximize calibration sensitivity under the specified empirical "
            "false-match ceiling. Ties favor lower false-match rate then "
            "higher threshold."
        ),
        "uncertainty": (
            "One-sided exact 95% limits on a seeded subset with each writer "
            "and source group used once per class. This assumes independent "
            "representative writers in the sampled population."
        ),
        "pair_sampling": (
            "Cycle among positive writers and negative writer dyads with equal "
            "sampled class targets. Reserve cross-topic positives and same-topic "
            "negatives. Report metrics on shared scoreable pairs."
        ),
        "embedding": embedding.identity if embedding is not None else None,
        "coverage": {},
        "held_out": None,
    }
    try:
        partitions, groups = partition(examples, seed)
    except ValueError as exc:
        raise InsufficientCorpus(str(exc), evaluation) from exc
    train = partitions["training"]
    try:
        character_model = fit_character_model([e.document for e in train])
    except ValueError as exc:
        raise InsufficientCorpus(
            "The training authors have no usable character vocabulary.", evaluation
        ) from exc
    scorer = PairScorer(character_model, embedding=embedding)
    feature_sets = dict(FEATURE_SETS)
    if embedding is not None:
        feature_sets["character_ppm_style_embedding"] = (
            *FEATURE_SETS["character_ppm_style"],
            "embedding_cosine",
        )
    rows = {}
    coverage = evaluation["coverage"]
    features = tuple(feature_sets.values())[-1]
    for index, split in enumerate(SPLITS):
        rows[split], coverage[split] = _observe(
            scorer,
            partitions[split],
            groups,
            seed + index,
            max_pairs,
            features,
            bundle_size,
        )
    for name in ("training", "calibration"):
        if {0, 1} != set(_labels(rows[name])):
            raise InsufficientCorpus(
                f"The {name} partition lacks both scoreable classes.", evaluation
            )
    cv, folds, cv_issue = _select_methods(
        train, seed, max_pairs, embedding, feature_sets, bundle_size
    )
    # No selection on calibration or final labels. A missing CV yields only
    # descriptive character-baseline evaluation and can never qualify a model.
    selected = min(cv, key=cv.get) if cv else "character"
    models = {
        k: _calibrate(
            _fit(rows["training"], cols),
            rows["calibration"],
            max_false_match_rate,
            bundle_size,
        )
        for k, cols in feature_sets.items()
    }
    selected_model = models[selected]
    conditions = _development_scope(rows["calibration"], selected_model)
    test = rows["test"]
    scoped = [row for row in test if _within_scope(row[0], row[1], conditions)]
    audit = _writer_audit(scoped, selected_model, seed)
    message_audit = None
    if any(c["message_documents"] for c in coverage.values()):
        challenge = [
            (a, b, v)
            for a, b, v in scoped
            if a.is_message
            and b.is_message
            and (
                different_recipients(a, b) if a.author == b.author else same_event(a, b)
            )
        ]
        message_audit = _writer_audit(challenge, selected_model, seed)
    final = {}
    for name, model in models.items():
        final[name] = _breakdowns(test, model)
        final[name]["writer_disjoint"] = _writer_audit(test, model, seed)
    model = selected_model | _qualify(
        selected_model,
        conditions,
        test,
        coverage,
        final[selected],
        metadata["provenance"],
        cv_issue,
        audit,
        message_audit,
    )
    evaluation.update(
        selected=selected,
        development_folds=folds,
        development_issue=cv_issue,
        development_brier=cv if report_performance else None,
        held_out=final if report_performance else None,
        in_scope_held_out=(
            _breakdowns(scoped, model)
            | {
                "writer_disjoint": audit,
                "message_challenge_writer_disjoint": message_audit,
            }
        )
        if report_performance
        else None,
    )
    sampled = coverage["test"]["sampled_pairs"]
    qualified = len(scoped) if model["validated"] else 0
    evaluation["deployment_coverage"] = {
        "sampled_pairs": sampled,
        "scoreable_pairs": len(test),
        "within_calibration_scope": len(scoped),
        "pairs_with_probability": qualified,
        "abstained_pairs": sampled - qualified,
        "coverage": qualified / sampled if sampled else None,
    }
    if report_performance:
        for previous, name in pairwise(final):
            final[name]["delta_from_preceding_method"] = {
                key: final[name][key] - final[previous][key]
                if final[name][key] is not None and final[previous][key] is not None
                else None
                for key in ("roc_auc", "brier")
            }
    references = defaultdict(list)
    for e in train:
        references[e.author].append(e.document)
    digest = hashlib.sha256(json.dumps(corpus, sort_keys=True).encode()).hexdigest()
    return {
        "version": VERSION,
        "method_version": METHOD_VERSION,
        "linguistic_version": LINGUISTIC_VERSION,
        "sklearn_version": sklearn.__version__,
        "corpus": metadata | {"sha256": digest},
        "character_model": character_model,
        "reference_prevalence": reference_prevalence(references),
        "model": model,
        "evaluation": evaluation,
    }


def probability_report(
    artifact,
    features,
    *,
    population=None,
    language=None,
    genres=(),
    lengths=(),
    base_rate=None,
    document_counts=(1, 1),
    independent_sources=False,
    embedding_identity=None,
):
    if base_rate is not None and (
        isinstance(base_rate, bool)
        or not isinstance(base_rate, (float, int))
        or not 0 < base_rate < 1
    ):
        raise ValueError(
            "The requested same-author base rate must be between zero and one."
        )
    result = {"probability": None, "reason": None, "requested_base_rate": base_rate}
    if not artifact:
        return result | {"reason": "No calibrated model was supplied."}
    model = artifact["model"]
    corpus = artifact["corpus"]
    result.update(
        calibration_base_rate=model["base_rate"],
        calibration_population=corpus["population"],
        calibration_language=corpus["language"],
        corpus_version=corpus["version"],
        calibrated_bundle_size=model["bundle_size"],
        max_false_match_rate=model["max_false_match_rate"],
    )
    if not model["validated"] or corpus["provenance"] != "verified":
        return result | {
            "reason": model["reason"] or "The model lacks independent validation."
        }
    if tuple(document_counts) != (model["bundle_size"],) * 2:
        return result | {
            "reason": f"Calibration requires {model['bundle_size']} documents per side."
        }
    if not independent_sources:
        return result | {
            "reason": "Confirm independent passages from separate conversations."
        }
    if population != corpus["population"] or language != corpus["language"]:
        return result | {
            "reason": "The declared population or language does not match calibration."
        }
    if len(genres) != 2 or len(lengths) != 2:
        return result | {"reason": "Declare both genres and scored word counts."}
    key, ordered_lengths = _condition(genres, lengths)
    condition = [list(c) for c in key]
    if not any(
        row["condition"] == condition and _in_range(ordered_lengths, row["word_ranges"])
        for row in model["supported_conditions"]
    ):
        return result | {
            "reason": "The genre and word counts lack comparable held-out validation."
        }
    if (
        "embedding_cosine" in model["features"]
        and embedding_identity != artifact["evaluation"]["embedding"]
    ):
        return result | {
            "reason": "The embedding model differs from the evaluated revision."
        }
    if any(
        features.get(k) is None or not math.isfinite(features[k])
        for k in model["features"]
    ):
        return result | {"reason": "One or more required measurements are unavailable."}
    logit = _logit(model, features)
    probability = _sigmoid(logit)
    prior = model["base_rate"]
    result.update(
        probability=probability,
        decision_threshold=model["threshold"],
        meets_threshold=probability >= model["threshold"],
        applied_base_rate=prior,
        prior_odds_multiplier=1.0,
    )
    if base_rate is not None and base_rate != prior:
        multiplier = base_rate / (1 - base_rate) * ((1 - prior) / prior)
        threshold = model["threshold"]
        result.update(
            probability=_sigmoid(logit + math.log(multiplier)),
            decision_threshold=multiplier
            * threshold
            / ((1 - threshold) + multiplier * threshold),
            applied_base_rate=base_rate,
            prior_odds_multiplier=multiplier,
            prior_assumption=(
                "The odds adjustment assumes stable feature distributions conditional "
                "on authorship. The decision threshold uses the same adjustment."
            ),
        )
    return result
