"""Apply the published PhotoBook style model to external 12-writer search rosters."""

import argparse
import json
import os
from pathlib import Path

from scripts.evaluate_writer_recovery import (
    FAMILIES,
    VERSION,
    _digest,
    _observations,
    _outcomes,
    _predict,
    _read,
    _result,
    _verify_confirmation,
)

MODEL_FILE = Path(__file__).with_name("photobook-writer-style-v1.json")
MODEL_SHA256 = "e45fe343fe97c94bdd49feb7a41ee6770c4d63d3d78d06037c0c40f7bb8d2820"
SEED = 1729
ROSTER_SIZE = 12


def frozen_model():
    from core.analysis.operations import OPERATIONS
    from text.analysis.authorship_features import METHODS
    from text.analysis.full_writing_search import OPERATION

    frozen = json.loads(MODEL_FILE.read_text(encoding="utf-8"))
    if _digest(frozen) != MODEL_SHA256:
        raise ValueError("Frozen PhotoBook model parameters or provenance changed.")
    if (
        frozen["protocol"] != VERSION
        or frozen["features"] != [*METHODS, *FAMILIES]
        or OPERATIONS[OPERATION].version != "4"
    ):
        raise ValueError("Feature order, recovery protocol or comparison rule changed.")
    return frozen


def _paired(rows, names):
    result = _outcomes(rows, names)
    counts = result["transitions"]
    retained = counts.get("present_correct_to_correct", 0)
    old, new = result["correct_v4_selected"]
    result["correct_leads"] = {
        "retained": retained,
        "gained": new - retained,
        "lost": old - retained,
    }
    result["frozen_scorable"] = {
        label: sum(r.present == present and len(r.features) >= 2 for r in rows)
        for label, present in (("present", True), ("absent", False))
    }
    return result


def evaluate(source, targets, *, test_split=False):
    from text.analysis.pair_corpus import partition, source_groups

    frozen = frozen_model()
    if _digest(source) != frozen["source_sha256"]:
        raise ValueError(
            "Supply the original PhotoBook source manifest for the overlap audit."
        )
    _, source_rows = _read(source)
    cohorts = []
    inputs = []
    for target in targets:
        meta, rows = _read(target)
        if source.get("archive_sha256") and (
            target.get("archive_sha256") == source["archive_sha256"]
        ):
            raise ValueError(
                "The transfer target comes from the PhotoBook source archive."
            )
        if test_split:
            splits, groups = partition(rows, SEED)
            rows = splits["test"]
        else:
            groups = source_groups(rows)
        cohorts.append((rows, groups))
        inputs.append(
            {
                "version": meta["version"],
                "population": meta["population"],
                "provenance": meta["provenance"],
                "manifest_sha256": _digest(target),
                "documents_used": len(rows),
                "conversations_used": len({r.conversation for r in rows}),
            }
        )
    if not cohorts:
        raise ValueError("Supply at least one target roster.")
    _verify_confirmation([source_rows, *(rows for rows, _ in cohorts)], ROSTER_SIZE)
    result = {
        "model_sha256": MODEL_SHA256,
        "frozen_model": frozen,
        "comparator": "full_writing_search/v4",
        "target_selection": "existing test split" if test_split else "whole rosters",
        "seed": SEED,
        "roster_present_absent": [ROSTER_SIZE, ROSTER_SIZE - 1],
        "targets": inputs,
        "probability": None,
    }
    if any(i["provenance"] == "synthetic" for i in inputs):
        return result | {
            "reason": "Synthetic targets do not supply performance evidence."
        }

    variant = frozen["variant"]
    models, cutoffs = {variant: frozen["model"]}, {variant: frozen["cutoff"]}
    pooled, predictions = [], []
    for (rows, groups), target in zip(cohorts, inputs, strict=True):
        trials = _observations("test", rows, groups, SEED)
        names = [_predict(row, variant, models, cutoffs) for row in trials]
        target.update(_result(trials, names, summarize=_paired))
        pooled.extend(trials)
        predictions.extend(names)
    result["pooled"] = _result(pooled, predictions, summarize=_paired)
    return result


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", required=True, help="Original PhotoBook corpus manifest."
    )
    parser.add_argument("targets", nargs="+", help="Independent evaluation manifests.")
    parser.add_argument(
        "--test-split",
        action="store_true",
        help="Use only the established seed-1729 test partition of each target.",
    )
    args = parser.parse_args()
    try:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
        django.setup()
        from text.analysis.pair_training import load_json

        limit = 32 * 1024 * 1024
        report = evaluate(
            load_json(args.source, limit),
            (load_json(path, limit) for path in args.targets),
            test_split=args.test_split,
        )
    except (ValueError, OSError, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
