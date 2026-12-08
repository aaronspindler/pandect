from dataclasses import replace
from types import SimpleNamespace

import numpy as np
from django.test import SimpleTestCase

from scripts.evaluate_writer_recovery import (
    BASE,
    Search,
    _choose,
    _fit,
    _outcomes,
    _profile,
    _proposal,
    _verify_confirmation,
    evaluate,
    message_counts,
)
from text.analysis.pair_linguistics import prepare_document
from text.tests.test_pair_training import corpus


class WriterRecoveryTests(SimpleTestCase):
    def test_surfacing_features_preserve_case_and_exclude_quoted_language(self):
        expected = message_counts("Look at this?!")
        replaced = message_counts(
            "Walk at this?!\n> unwanted TOPIC and copied content."
        )
        for left, right in zip(expected, replaced, strict=True):
            np.testing.assert_equal(left, right)
        self.assertFalse(
            np.array_equal(message_counts("look at this?!")[0], expected[0])
        )
        self.assertFalse(
            np.array_equal(message_counts("Look at this.")[1], expected[1])
        )

    def test_reference_contexts_have_equal_weight(self):
        keys = ("a", "b", "c")
        docs = {
            k: SimpleNamespace(conversation="ab" if k != "c" else "c", recipient="r")
            for k in keys
        }
        counts = {
            "a": message_counts("Hello."),
            "b": message_counts("Hello."),
            "c": message_counts("hello?"),
        }
        together = _profile(keys, docs, counts.__getitem__)
        first = _profile(keys[:2], docs, counts.__getitem__)
        second = _profile(keys[2:], docs, counts.__getitem__)
        for full, one, two in zip(together, first, second, strict=True):
            np.testing.assert_allclose(full**2, (one**2 + two**2) / 2)

    def test_development_bounds_both_types_of_wrong_leads_and_ties_retain_v4(self):
        def row(present, v4, a, b):
            return Search(
                "a", 4, present, v4, {"a" if present else "c": [a], "b": [b]}, True
            )

        models = {"raw": {"coef": [1], "intercept": 0}}
        easy = row(True, None, 5, 2)
        no_name = row(False, None, 3, 2)
        chosen, thresholds, totals = _choose([easy, no_name], models)
        self.assertEqual((chosen, thresholds[chosen]), ("raw", 8))
        self.assertEqual(
            totals["raw"], dict(correct=1, absent_false=0, present_wrong=0)
        )
        for high_wrong in (row(False, None, 5, 2), row(True, None, 2, 5)):
            self.assertEqual(_choose([easy, high_wrong], models)[0], BASE)
        self.assertEqual(_choose([replace(easy, v4="a"), no_name], models)[0], BASE)
        self.assertEqual(_proposal(row(True, None, 2, 2), models["raw"]), (None, None))

    def test_training_equalizes_each_donor_class_across_nested_query_sizes(self):
        plus, minus = [1] * 8, [0] * 8
        one = Search("a", 8, True, None, {"a": plus, "b": minus}, True)
        two = Search("b", 8, True, None, {"a": plus, "b": minus}, True)
        a, b = _fit([one, two]), _fit([one, one, one, two])
        for variant in a:
            np.testing.assert_allclose(
                a[variant]["coef"], b[variant]["coef"], atol=1e-10
            )
            self.assertAlmostEqual(a[variant]["intercept"], b[variant]["intercept"])

    def test_paired_counts_preserve_replaced_and_new_errors(self):
        rows = [
            Search("d", size, present, v4, {}, True)
            for size, present, v4 in [
                (4, True, "d"),
                (8, True, None),
                (2, False, "x"),
                (4, False, "x"),
                (8, False, None),
            ]
        ]
        result = _outcomes(rows, [None, "d", "y", None, "z"])
        self.assertEqual(result["correct_v4_selected"], [1, 1])
        self.assertEqual(result["absent_false_v4_selected"], [2, 2])
        counts = result["transitions"]
        for name in (
            "absent_abstain_to_false",
            "absent_false_to_abstain",
            "absent_false_changed_candidate",
            "present_correct_to_abstain",
            "present_abstain_to_correct",
        ):
            self.assertEqual(counts[name], 1)
        self.assertEqual(result["writers_per_transition"]["absent_attempted"], 1)
        self.assertEqual(
            result["unique_writers_v4_selected"]["present_correct"], [1, 1]
        )
        self.assertEqual(result["unique_writers_v4_selected"]["absent_false"], [1, 1])

    def test_confirmation_blocks_leakage_against_original_and_other_fresh_rosters(self):
        def writer(i, text):
            return SimpleNamespace(
                author="a" + i, conversation="c" + i, document=prepare_document(i, text)
            )

        old = writer("1", "this is archive material")
        new = writer("2", "a different conversation")
        _verify_confirmation([[old], [new]], 1)
        for rows, reason in (
            ([[old], [writer("1", "unrelated")]], "writers"),
            ([[old], [new, writer("3", "another")]], "writer count"),
            ([[old], [new], [writer("3", "A DIFFERENT conversation!")]], "copy-linked"),
        ):
            with self.assertRaisesRegex(ValueError, reason):
                _verify_confirmation(rows, 1)

    def test_synthetic_manifest_withholds_all_performance(self):
        data = corpus()
        for row in data["documents"]:
            row["recipient"] = "recipient-" + row["topic"]
        report = evaluate(data)
        self.assertIsNone(report["probability"])
        self.assertNotIn("original_test", report)
