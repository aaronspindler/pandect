from collections import Counter
from dataclasses import replace
from unittest.mock import patch

from django.test import SimpleTestCase

from scripts import writer_multicorpus_methods as methods
from scripts.evaluate_writer_recovery import Search, _counts, _fit


def search(*, donor="a", present=True, nominee="a", values=(3, 1)):
    names = (donor, "rival") if present else ("outside1", "outside2")
    features = {
        name: [value] + [0] * 7 for name, value in zip(names, values, strict=True)
    }
    return Search(donor, 4, present, nominee, features, True)


MODEL = {"coef": [1] + [0] * 7, "intercept": 0}


class WriterMulticorpusMethodsTests(SimpleTestCase):
    def test_fit_weights_corpora_donors_and_classes_and_ignores_absent_queries(self):
        small = search(values=(1, 2))
        large_a = search(donor="b", values=(3, 4))
        large_b = search(donor="c", values=(5, 6))
        training = {
            "first": [small, small, search(present=False, values=(80, 90))],
            "second": [large_a, large_b, large_b, replace(large_b, features={})],
        }
        with patch.object(methods, "_fit_models", return_value={"style": MODEL}) as fit:
            self.assertEqual(methods.fit_model(training), MODEL)
        x, y, weights, widths = fit.call_args.args
        self.assertEqual(widths, (("style", 8),))
        mass = Counter()
        for vector, label, weight in zip(x, y, weights, strict=True):
            mass[int(vector[0]), label] += weight
        self.assertEqual(
            mass,
            {
                (1, 1): 1.5,
                (2, 0): 1.5,
                (3, 1): 0.75,
                (4, 0): 0.75,
                (5, 1): 0.75,
                (6, 0): 0.75,
            },
        )
        first = methods.fit_model({"one": [small], "two": [large_a]})
        self.assertEqual(first, _fit([small, large_a])["raw_and_style"])
        with self.assertRaisesRegex(ValueError, "two source"):
            methods.fit_model({"one": [small]})
        with self.assertRaisesRegex(ValueError, "No eligible"):
            methods.fit_model({"one": [], "two": [small]})

    def test_gate_never_creates_or_replaces_a_lead_and_uses_signed_margin(self):
        # Nominee "a" has logit 2, runner up has 3. Signed strength is 1.
        row = search(values=(2, 3))
        above = {"mode": "above", "exclusive_minimum": 1}
        self.assertIsNone(methods.decide(row, MODEL, "gate", above))
        self.assertEqual(methods.decide(row, MODEL, "rerank", above), "rival")
        all_scores = {"mode": "all"}
        self.assertEqual(methods.decide(row, MODEL, "gate", all_scores), "a")
        for missing in (
            replace(row, v4=None),
            replace(row, v4="missing"),
            replace(row, features={}),
            replace(row, rankable=False),
        ):
            self.assertIsNone(methods.decide(missing, MODEL, "gate", all_scores))
        tied = search(values=(2, 2))
        self.assertIsNone(methods.decide(tied, MODEL, "rerank", all_scores))
        self.assertEqual(methods.decide(tied, MODEL, "gate", above), "a")

    def test_calibration_uses_tied_error_order_statistics_and_both_budgets(self):
        def outside(value):
            return search(present=False, nominee="outside1", values=(value, value - 1))

        dev = [outside(n) for n in (5, 5, 2, 1)]
        dev.append(search(nominee=None, values=(3, 6)))  # Wrong rerank strength 9.
        dev.append(search(values=(9, 1)))
        for rule, bound in (("gate", 3), ("rerank", 9)):
            cutoff = methods.calibrate(dev, MODEL, rule)
            self.assertEqual(
                cutoff,
                {
                    "mode": "above",
                    "exclusive_minimum": bound,
                    "absent_false_budget": 2,
                    "present_wrong_budget": 0,
                },
            )
            proposed = [methods.decide(r, MODEL, rule, cutoff) for r in dev]
            self.assertEqual(_counts(dev, proposed), (1, 2 if rule == "gate" else 0, 0))
        tied = [outside(5), outside(5), search(values=(4, 3))]
        cutoff = methods.calibrate(tied, MODEL, "gate")
        self.assertTrue(
            all(methods.decide(r, MODEL, "gate", cutoff) is None for r in tied)
        )
        self.assertEqual(
            methods.decide(search(values=(7, 5)), MODEL, "gate", cutoff), "a"
        )

    def test_calibration_handles_no_usable_data_and_accept_all(self):
        positive = search()
        negative = search(present=False, nominee=None)
        self.assertEqual(
            methods.calibrate([positive, negative], MODEL, "gate")["mode"], "all"
        )
        for rows in ([], [positive], [replace(positive, v4=None), negative]):
            cutoff = methods.calibrate(rows, MODEL, "gate")
            self.assertEqual(cutoff["mode"], "none")
            self.assertIsNone(methods.decide(positive, MODEL, "gate", cutoff))
