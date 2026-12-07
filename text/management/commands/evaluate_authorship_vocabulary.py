"""Compare frozen character vocabularies on identical author-held-out trials."""

import json
from statistics import mean

from django.core.management.base import BaseCommand, CommandError

from text.analysis.pair_corpus import (
    enough_writing,
    generate_pairs,
    partition,
    read_examples,
)
from text.analysis.pair_methods import (
    PairScorer,
    default_character_model,
    fit_character_model,
)
from text.analysis.pair_training import load_json


def _measure_documents(model, documents):
    from scipy.sparse import csr_matrix, vstack

    scorer = PairScorer(model)
    width = scorer.character_metadata["vocabulary_size"]
    vectors, usable = [], []
    matched = total = 0
    fractions = []
    for doc in documents:
        vector, hits, n = scorer.prepare_characters(doc)
        vectors.append(vector if vector is not None else csr_matrix((1, width)))
        usable.append(vector is not None)
        matched += hits
        total += n
        if n:
            fractions.append(hits / n)
    coverage = {
        **scorer.character_metadata,
        "held_out_documents": len(documents),
        "documents_with_four_grams": len(fractions),
        "documents_with_vector": sum(usable),
        "matched_occurrences": matched,
        "total_occurrences": total,
        "occurrence_coverage": matched / total if total else None,
        "mean_document_coverage": mean(fractions) if fractions else None,
    }
    return vstack(vectors, format="csr"), usable, coverage


def _cosine(matrix, usable, a, b):
    from numpy import median
    from sklearn.metrics.pairwise import cosine_similarity

    left = [i for i in a if usable[i]]
    right = [i for i in b if usable[i]]
    if not (left and right):
        return None
    # The training sampler gives each document its own independent source
    # group within a sample. The group-balanced median is the matrix median.
    scores = cosine_similarity(matrix[left], matrix[right])
    return float(median(scores.clip(0, 1)))


def evaluate(corpus, seed, max_pairs):
    from sklearn.metrics import roc_auc_score

    metadata, examples = read_examples(corpus)
    splits, groups = partition(examples, seed)
    training = splits["training"]
    test = splits["test"]
    documents = [row.document for row in test]
    indices = {doc.id: i for i, doc in enumerate(documents)}
    models = {
        "bundled": default_character_model(),
        "training": fit_character_model(row.document for row in training)
        | {"corpus": metadata["version"] + " training split"},
    }
    measurements = {
        name: _measure_documents(model, documents) for name, model in models.items()
    }
    trials = {}
    for size in (1, 2, 4, 8):
        pairs = generate_pairs(
            test, groups, seed=seed + 2, max_pairs=max_pairs, bundle_size=size
        )
        labels, scores = [], {name: [] for name in models}
        measurable = dict.fromkeys(models, 0)
        eligible = 0
        for a, b in pairs:
            if not (enough_writing(a) and enough_writing(b)):
                continue
            eligible += 1
            left, right = (
                [indices[d.id] for d in sample.documents] for sample in (a, b)
            )
            values = {
                name: _cosine(matrix, usable, left, right)
                for name, (matrix, usable, _) in measurements.items()
            }
            for name, value in values.items():
                measurable[name] += value is not None
            if all(value is not None for value in values.values()):
                labels.append(int(a.author == b.author))
                for name in models:
                    scores[name].append(values[name])
        report_auc = len(set(labels)) == 2 and metadata["provenance"] != "synthetic"
        trials[str(size)] = {
            "sampled_pairs": len(pairs),
            "sufficient_writing_pairs": eligible,
            "measurable_pairs": measurable,
            "common_pairs": len(labels),
            "common_same_author_pairs": sum(labels),
            "common_different_author_pairs": len(labels) - sum(labels),
            "common_pair_raw_cosine_roc_auc": {
                name: float(roc_auc_score(labels, scores[name])) if report_auc else None
                for name in models
            },
        }
    return {
        "corpus": metadata,
        "split_seed": seed,
        "max_pairs": max_pairs,
        "authors": {k: len({row.author for row in rows}) for k, rows in splits.items()},
        "models": {name: info for name, (_, _, info) in measurements.items()},
        "held_out_trials_by_documents_per_side": trials,
        "interpretation": (
            "Coverage uses all final-test documents. Raw cosine ROC-AUC measures "
            "ranking on the same measurable trials meeting writing minima under both "
            "vocabularies. Synthetic corpora and trials missing either class have "
            "no reported ROC-AUC."
        ),
    }


class Command(BaseCommand):
    help = "Compare frozen four-gram vocabularies on held-out authors."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("corpus")
        parser.add_argument("--seed", type=int, default=1729)
        parser.add_argument("--max-pairs", type=int, default=200)

    def handle(self, *args, **options):
        try:
            corpus = load_json(options["corpus"], 32 * 1024 * 1024)
            report = evaluate(corpus, options["seed"], options["max_pairs"])
        except (OSError, TypeError, ValueError, RecursionError, ImportError) as exc:
            raise CommandError(f"Vocabulary evaluation failed: {exc}") from exc
        self.stdout.write(json.dumps(report, indent=2, allow_nan=False))
