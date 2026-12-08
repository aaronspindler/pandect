"""Train on three conversation datasets and evaluate searches in the fourth."""

import argparse
import json
import os
from collections import defaultdict
from pathlib import Path

from scripts.evaluate_frozen_writer_transfer import SEED, _paired, frozen_model
from scripts.evaluate_writer_recovery import _digest, _observations, _predict, _result
from scripts.writer_multicorpus_methods import calibrate, decide, fit_model


def _summary(rows, names):
    counts = _paired(rows, names)
    counts["model_scorable"] = counts.pop("frozen_scorable")
    return counts


def _measure(rosters):
    """Measure each case within its own roster; do not pool candidate references."""
    measured = {}
    for dataset, inventory in rosters.items():
        stages = defaultdict(list)
        test_rosters = {}
        for roster in inventory:
            phase = "training" if roster.roles == ("fit",) else "test"
            rows = _observations(phase, roster.rows, roster.groups, SEED)
            for role in roster.roles:
                if role == "fit":
                    stages[role].extend(row for row in rows if row.present)
                else:
                    stages[role].extend(rows)
            if "test" in roster.roles:
                test_rosters[roster.name] = rows
        measured[dataset] = (stages, test_rosters)
    return measured


def evaluate(rosters):
    frozen = frozen_model()
    measured = _measure(rosters)
    pooled_rows = []
    pooled_names = defaultdict(list)
    external_rows = []
    external_names = defaultdict(list)
    folds = {}
    for target in measured:
        sources = {
            key: stages for key, (stages, _) in measured.items() if key != target
        }
        model = fit_model({key: stages["fit"] for key, stages in sources.items()})
        dev = [row for stages in sources.values() for row in stages["calibration"]]
        candidates = {"gate": (model, "gate"), "rerank": (model, "rerank")}
        if target != "photobook":
            candidates["photobook_gate"] = (frozen["model"], "gate")
        cutoffs = {
            key: calibrate(dev, weights, policy)
            for key, (weights, policy) in candidates.items()
        }
        dev_counts = {
            key: _summary(dev, [decide(r, weights, policy, cutoffs[key]) for r in dev])
            for key, (weights, policy) in candidates.items()
        }

        stages, test_rosters = measured[target]
        test = stages["test"]
        predictions = {
            key: [decide(r, weights, policy, cutoffs[key]) for r in test]
            for key, (weights, policy) in candidates.items()
        }
        if target != "photobook":
            variant = frozen["variant"]
            predictions["photobook_frozen"] = [
                _predict(
                    r, variant, {variant: frozen["model"]}, {variant: frozen["cutoff"]}
                )
                for r in test
            ]
        folds[target] = {
            "sources": list(sources),
            "source_fit_searches": {
                key: len(stages["fit"]) for key, stages in sources.items()
            },
            "source_development_searches": {
                key: len(stages["calibration"]) for key, stages in sources.items()
            },
            "model": model,
            "cutoffs": cutoffs,
            "policy_sha256": _digest({"model": model, "cutoffs": cutoffs}),
            "development": dev_counts,
            "test": {
                key: _result(test, names, summarize=_summary)
                for key, names in predictions.items()
            },
            "gate_by_roster": {
                name: _summary(
                    rows, [decide(r, model, "gate", cutoffs["gate"]) for r in rows]
                )
                for name, rows in test_rosters.items()
            },
        }
        pooled_rows.extend(test)
        for key in ("gate", "rerank"):
            pooled_names[key].extend(predictions[key])
        if target != "photobook":
            external_rows.extend(test)
            for key, names in predictions.items():
                external_names[key].extend(names)
    return {
        "protocol": "multicorpus-writer-search-v1",
        "comparator": "full_writing_search/v4",
        "seed": SEED,
        "features": frozen["features"],
        "probability": None,
        "inputs": {
            dataset: [r.metadata() for r in inventory]
            for dataset, inventory in rosters.items()
        },
        "folds": folds,
        "all_datasets": {
            key: _summary(pooled_rows, names) for key, names in pooled_names.items()
        },
        "outside_photobook": {
            key: _summary(external_rows, names) for key, names in external_names.items()
        },
    }


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roster_directory", type=Path)
    parser.add_argument("nus_manifest", type=Path)
    args = parser.parse_args()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
    django.setup()
    from scripts.writer_dataset_rosters import load_rosters

    try:
        rosters = load_rosters(args.roster_directory, args.nus_manifest)
        print(json.dumps(evaluate(rosters), indent=2, allow_nan=False))
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
