import io
import json
import math
import random
import tempfile
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from text.analysis.pair_corpus import generate_pairs, partition, read_examples
from text.analysis.pair_methods import fit_character_model
from text.analysis.pair_training import (
    _development_scope,
    _metrics,
    _qualify,
    _select_threshold,
    _writer_audit,
    load_artifact,
    probability_report,
    train_verifier,
    validate_artifact,
)


def corpus():
    rng = random.Random(61)
    words = (
        "please will you keep the small new pages for next monday "
        "return later today here near home follow our letters read them".split()
    )
    rows = []
    for writer in range(15):
        for topic in ("garden", "travel", "books"):
            identifier = f"{writer}-{topic}"
            passage = " ".join(rng.choices(words, k=48))
            habit = "I cannot." if writer % 2 else "i can't!"
            rows.append(
                {
                    "id": identifier,
                    "author": str(writer),
                    "conversation": identifier,
                    "topic": topic,
                    "genre": "message",
                    "text": f"{topic} {habit} {passage}.",
                }
            )
    return {
        "version": "synthetic-test-v1",
        "language": "English",
        "population": "Generated test writers",
        "provenance": "synthetic",
        "documents": rows,
    }


class PartitionTests(SimpleTestCase):
    def test_verified_message_labels_require_independent_source_references(self):
        study = corpus() | {"provenance": "verified"}
        with self.assertRaisesMessage(ValueError, "author_reference"):
            read_examples(study)
        for doc in study["documents"]:
            doc["author_reference"] = "observed session " + doc["id"]
        study["documents"][0]["event"] = "shared event"
        with self.assertRaisesMessage(ValueError, "event_reference"):
            read_examples(study)
        study["documents"][0]["event_reference"] = "session event record"
        metadata, _ = read_examples(study)
        self.assertEqual(metadata["provenance"], "verified")

    def test_conversations_authors_and_copied_passages_stay_in_one_partition(self):
        data = corpus()
        rows = data["documents"]
        rows[0]["conversation"] = rows[3]["conversation"]
        segment = "chimes from the clock were heard in the old town square every day"
        rows[4]["text"] += " " + segment + " around noon."
        rows[7]["text"] = (
            "Even at night " + segment.upper() + " near the gate. " + rows[7]["text"]
        )
        _, examples = read_examples(data)
        splits, sources = partition(examples, 73)
        membership = {
            e.document.id: name for name, values in splits.items() for e in values
        }
        self.assertEqual(membership[rows[0]["id"]], membership[rows[7]["id"]])
        self.assertEqual(sources[rows[4]["id"]], sources[rows[7]["id"]])
        for a, b in combinations(splits.values(), 2):
            for field in ("author", "conversation"):
                self.assertTrue(
                    {getattr(e, field) for e in a}.isdisjoint(
                        getattr(e, field) for e in b
                    )
                )
        for group in splits.values():
            pairs = generate_pairs(group, sources, seed=1, max_pairs=16)
            self.assertTrue(
                any(a.author == b.author and a.topic != b.topic for a, b in pairs)
            )
            self.assertTrue(
                any(a.author != b.author and a.topic == b.topic for a, b in pairs)
            )
            self.assertTrue(all(a.groups.isdisjoint(b.groups) for a, b in pairs))

    def test_sampling_balances_writers_and_dyads_with_unequal_document_counts(self):
        from collections import Counter

        rows = corpus()
        original = rows["documents"][0]
        rows["documents"].extend(
            dict(
                original,
                id=f"extra-{i}",
                conversation=f"extra-{i}",
                text=f"Unique contribution number {i} to this collection.",
            )
            for i in range(50)
        )
        _, examples = read_examples(rows)
        groups = {e.document.id: i for i, e in enumerate(examples)}
        pairs = generate_pairs(examples, groups, seed=2, max_pairs=30)
        writers = Counter(a.author for a, b in pairs if a.author == b.author)
        dyads = Counter(
            tuple(sorted((a.author, b.author)))
            for a, b in pairs
            if a.author != b.author
        )
        self.assertEqual(len(writers), 15)
        self.assertEqual(len(dyads), 15)
        self.assertEqual(max(writers.values()), 1)
        self.assertEqual(max(dyads.values()), 1)

    def test_bundles_are_independent_and_keep_context_labels(self):
        rows = corpus()
        documents = []
        for w in range(3):
            for i in range(32):
                identifier = f"{w}-{i}"
                documents.append(
                    dict(
                        id=identifier,
                        author=str(w),
                        genre="message",
                        conversation=f"{w}-{i % 16}",
                        topic=str(i // 16),
                        recipient=f"r{i % 16}",
                        event="fair",
                        text=identifier,
                    )
                )
        _, examples = read_examples(rows | {"documents": documents})
        groups = {e.document.id: e.conversation for e in examples}
        for size in (1, 2, 4, 8):
            with self.subTest(size=size):
                pairs = generate_pairs(
                    examples, groups, seed=17, max_pairs=32, bundle_size=size
                )
                self.assertTrue(pairs)
                for a, b in pairs:
                    self.assertTrue(a.groups.isdisjoint(b.groups))
                    self.assertEqual(len(a.documents), size)
                    self.assertEqual(len(a.groups), size)
                    self.assertEqual(a.events, {"fair"})
                    self.assertEqual(len(a.recipients), size)

    def test_repeated_originals_or_one_connected_conversation_cannot_create_holdouts(
        self,
    ):
        for field in ("conversation", "text"):
            data = corpus()
            for row in data["documents"]:
                row[field] = data["documents"][0][field]
            _, examples = read_examples(data)
            with self.assertRaisesMessage(ValueError, "independent"):
                partition(examples, 2)

    def test_require_hard_pairs_and_verified_labels(self):
        data = corpus()
        for row in data["documents"]:
            row["topic"] = "one topic"
        data["provenance"] = "attributed"
        result = train_verifier(data, max_pairs=8)
        self.assertIn("development fold", result["evaluation"]["development_issue"])
        self.assertIn("independently verified", result["model"]["reason"])
        self.assertIsNotNone(result["evaluation"]["held_out"])
        data["provenance"] = "unknown"
        with self.assertRaisesMessage(ValueError, "provenance"):
            read_examples(data)


class TrainingTests(SimpleTestCase):
    def test_vocabulary_frozen_to_training_authors_and_synthetic_metrics_withheld(self):
        data = corpus()
        _, examples = read_examples(data)
        splits, _ = partition(examples, 1729)
        held_out = {e.document.id for e in splits["test"] + splits["calibration"]}
        for row in data["documents"]:
            if row["id"] in held_out:
                row["text"] += " ♜♞♝♛"
        with patch(
            "text.analysis.pair_training.fit_character_model", wraps=fit_character_model
        ) as fit:
            artifact = train_verifier(data, max_pairs=16)
        ids = [{d.id for d in call.args[0]} for call in fit.call_args_list]
        self.assertEqual(len(ids), 3)
        self.assertEqual(ids[1] | ids[2], ids[0])
        self.assertTrue(ids[1].isdisjoint(ids[2]))
        self.assertTrue(ids[0].isdisjoint(held_out))
        report = artifact["evaluation"]
        self.assertNotIn("♜♞♝♛", artifact["character_model"]["terms"])
        self.assertEqual(
            artifact["character_model"]["training_documents"], len(splits["training"])
        )
        self.assertIsNone(report["held_out"])
        self.assertFalse(artifact["model"]["validated"])
        self.assertIn("synthetic", probability_report(artifact, {})["reason"])
        for counts in report["coverage"].values():
            self.assertGreater(counts["same_author_cross_topic"], 0)
            self.assertGreater(counts["different_author_same_topic"], 0)
        self.assertTrue(artifact["reference_prevalence"])

    def test_command_round_trip_and_no_clobber(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, target = Path(tmp, "fixtures.json"), Path(tmp, "model.json")
            manifest.write_text(json.dumps(corpus()))
            out = io.StringIO()
            call_command(
                "train_pair_authorship",
                str(manifest),
                str(target),
                max_pairs=4,
                stdout=out,
            )
            artifact = load_artifact(target)
            self.assertFalse(json.loads(out.getvalue())["validated"])
            self.assertTrue(artifact["model"]["coefficients"])
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            before = target.read_bytes()
            with self.assertRaisesMessage(CommandError, "new artifact"):
                call_command("train_pair_authorship", str(manifest), str(target))
            self.assertEqual(target.read_bytes(), before)

    def test_sparse_bundle_command_reports_measurement_coverage_without_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, target = Path(tmp, "fixtures.json"), Path(tmp, "model.json")
            manifest.write_text(json.dumps(corpus()))
            out = io.StringIO()
            call_command(
                "train_pair_authorship",
                str(manifest),
                str(target),
                max_pairs=4,
                bundle_size=8,
                stdout=out,
            )
            result = json.loads(out.getvalue())
            self.assertFalse(target.exists())
            self.assertFalse(result["artifact_created"])
            self.assertEqual(result["status"], "insufficient_evidence")
            self.assertIsNone(result["evaluation"]["held_out"])
            self.assertEqual(
                result["evaluation"]["coverage"]["test"]["sampled_pairs"], 0
            )

    def test_unqualified_artifact_accepts_abstaining_threshold_and_rejects_bad_versions(
        self,
    ):
        result = train_verifier(corpus(), max_pairs=6)
        model = result["model"] | {"threshold": None}
        validate_artifact(result | {"model": model})
        for changes in (
            {"max_false_match_rate": "5%"},
            {"max_false_match_rate": 0},
            {"validated": True, "threshold": None},
        ):
            with self.assertRaisesMessage(ValueError, "calibration metadata"):
                validate_artifact(result | {"model": model | changes})
        with self.assertRaisesMessage(ValueError, "version"):
            validate_artifact(result | {"version": "pair-training-v1"})

    def test_evaluation_metrics_use_predicted_probabilities_and_dev_threshold(self):
        scores = _metrics([0, 1, 0, 1], [0.1, 0.7, 0.8, 0.9], 0.75, 0.5)
        self.assertEqual(scores["roc_auc"], 0.75)
        self.assertAlmostEqual(scores["brier"], (0.01 + 0.09 + 0.64 + 0.01) / 4)
        self.assertEqual(scores["false_match_rate"], 0.5)
        self.assertEqual(sum(b["pairs"] for b in scores["calibration_curve"]), 4)


class ProbabilityTests(SimpleTestCase):
    def setUp(self):
        self.artifact = {
            "corpus": {
                "population": "sample",
                "language": "en",
                "provenance": "verified",
                "version": "v1",
            },
            "model": {
                "validated": True,
                "reason": None,
                "base_rate": 0.5,
                "features": ["char_cosine"],
                "coefficients": [2],
                "intercept": -1,
                "threshold": 0.65,
                "bundle_size": 1,
                "max_false_match_rate": 0.05,
                "supported_conditions": [
                    {
                        "condition": [["email", "under 100"], ["post", "100–299"]],
                        "word_ranges": [[40, 80], [160, 180]],
                    }
                ],
            },
        }
        self.context = dict(
            population="sample",
            language="en",
            genres=("post", "email"),
            lengths=(175, 50),
            independent_sources=True,
        )

    def test_odds_adjustment_and_order(self):
        value = probability_report(self.artifact, {"char_cosine": 0.5}, **self.context)
        self.assertEqual(value["probability"], 0.5)
        alternate = self.context | {
            "genres": ("email", "post"),
            "lengths": (50, 175),
            "base_rate": 0.2,
        }
        result = probability_report(self.artifact, {"char_cosine": 0.5}, **alternate)
        self.assertAlmostEqual(result["probability"], 0.2)
        self.assertEqual(result["prior_odds_multiplier"], 0.25)
        self.assertIn("conditional", result["prior_assumption"])
        self.assertEqual(result["meets_threshold"], value["meets_threshold"])
        self.assertLess(result["decision_threshold"], value["decision_threshold"])

    def test_lengths_stay_with_genres_when_both_in_same_band(self):
        self.artifact["model"]["supported_conditions"] = [
            {
                "condition": [["email", "under 100"], ["post", "under 100"]],
                "word_ranges": [[40, 50], [75, 85]],
            }
        ]
        context = self.context | {"genres": ("post", "email")}
        raw = {"char_cosine": 0.6}
        observed = probability_report(
            self.artifact, raw, **(context | {"lengths": (80, 45)})
        )
        undeclared = probability_report(
            self.artifact, raw, **(context | {"lengths": (45, 80)})
        )
        self.assertIsNotNone(observed["probability"])
        self.assertIsNone(undeclared["probability"])

    def test_failure_on_one_prespecified_stratum_withholds_entire_model(self):
        # These synthetic rows exercise the release rule, not empirical performance.
        def rows(reverse_post=False):
            values = []
            for genre in ("email", "post"):
                for i in range(35):
                    a, b = [
                        SimpleNamespace(
                            author=f"{genre}{name}{i}",
                            genre=genre,
                            words=65,
                            groups={f"{genre}{name}{i}"},
                        )
                        for name in ("A", "B")
                    ]
                    for label, other in [(1, a), (0, b)]:
                        raw = 1 - label if reverse_post and genre == "post" else label
                        values.append((a, other, {"char_cosine": raw}))
            return values

        model = self.artifact["model"]
        conditions = _development_scope(rows(), model)
        self.assertEqual(len(conditions), 2)
        coverage = dict.fromkeys(
            ("calibration", "test"),
            {
                "scored_authors": 140,
                "message_documents": 0,
                "same_author_cross_topic": 15,
                "different_author_same_topic": 15,
                "same_author_pairs": 30,
                "different_author_pairs": 30,
            },
        )
        scores = {"roc_auc": 0.75, "brier": 0.2, "constant_prior_brier": 0.25}

        def qualify(test_rows):
            return _qualify(
                model,
                conditions,
                test_rows,
                coverage,
                scores,
                "verified",
                None,
                _writer_audit(test_rows, model, 7),
                None,
            )

        passing = qualify(rows())
        failed = qualify(rows(True))
        self.assertTrue(passing["validated"])
        self.assertFalse(failed["validated"])
        self.assertEqual(failed["supported_conditions"], conditions)
        coverage["test"].update(
            message_documents=2,
            different_author_shared_event=0,
            same_author_different_recipient=5,
        )
        self.assertIn("same-event", qualify(rows())["reason"])

    def test_writer_disjoint_uncertainty_ignores_repeated_trials(self):
        a, b = [SimpleNamespace(author=name, groups={name}) for name in ("A", "B")]
        audit = _writer_audit(
            [(a, b, {"char_cosine": 0})] * 100, self.artifact["model"], 3
        )
        self.assertEqual(audit["false_match"]["trials"], 1)
        self.assertEqual(audit["false_match"]["rate"], 0)
        self.assertAlmostEqual(audit["false_match"]["upper_95"], 0.95)
        self.assertIsNone(audit["sensitivity"]["lower_95"])

    def test_operating_point_maximizes_sensitivity_within_budget(self):
        self.assertEqual(
            _select_threshold([1, 0, 1, 0], [0.9, 0.8, 0.7, 0.6], 0.05), 0.9
        )
        self.assertEqual(
            _select_threshold([1, 0, 1, 0], [0.9, 0.8, 0.7, 0.6], 0.5), 0.7
        )
        self.assertIsNone(_select_threshold([0, 1], [0.9, 0.7], 0.05))

    def test_bundle_probability_requires_trained_side_sizes(self):
        self.artifact["model"]["bundle_size"] = 2
        raw = {"char_cosine": 0.5}
        self.assertIsNone(
            probability_report(self.artifact, raw, **self.context)["probability"]
        )
        self.assertEqual(
            probability_report(
                self.artifact, raw, document_counts=(2, 2), **self.context
            )["probability"],
            0.5,
        )

    def test_missing_or_unmatched_conditions_abstain(self):
        raw = {"char_cosine": 0.6}
        self.assertIsNone(probability_report(None, raw)["probability"])
        for context in [
            {"population": None},
            {"language": "unseen"},
            {"lengths": (1100, 20)},
            {"genres": ("email", "email")},
            {"document_counts": (2, 1)},
            {"independent_sources": False},
        ]:
            with self.subTest(context=context):
                report = probability_report(
                    self.artifact, raw, **(self.context | context)
                )
                self.assertIsNone(report["probability"])
                self.assertTrue(report["reason"])
        for raw in ({}, {"char_cosine": math.nan}):
            self.assertIsNone(
                probability_report(self.artifact, raw, **self.context)["probability"]
            )
        for prior in (0, 1, math.nan, True):
            with self.assertRaises(ValueError):
                probability_report(self.artifact, raw, base_rate=prior)
