from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from scripts import evaluate_multicorpus_writer_search as study
from scripts.evaluate_writer_recovery import Search


def search(writer, present, offset=0):
    nominated = writer if present else f"{writer}-other"
    return Search(
        writer,
        4,
        present,
        nominated,
        {nominated: [2 + offset] * 8, f"{writer}-rival": [offset] * 8},
        True,
    )


class MulticorpusWriterSearchTests(SimpleTestCase):
    def test_source_fit_uses_present_queries_and_test_keeps_both_conditions(self):
        archive = [
            SimpleNamespace(name="train", roles=("fit",), rows=["a"], groups={}),
            SimpleNamespace(
                name="dual", roles=("calibration", "test"), rows=["b"], groups={}
            ),
        ]

        def measure(phase, rows, groups, seed):
            return [search(rows[0], present) for present in (True, False)]

        with patch.object(study, "_observations", side_effect=measure) as observations:
            stages, test = study._measure({"one": archive})["one"]
        self.assertEqual(observations.call_count, 2)
        self.assertEqual([(r.donor, r.present) for r in stages["fit"]], [("a", True)])
        self.assertEqual(stages["test"], stages["calibration"])
        self.assertEqual(stages["test"], test["dual"])
        self.assertEqual([r.present for r in stages["test"]], [True, False])

    def test_every_cutoff_and_weight_excludes_entire_target_dataset(self):
        def observations(dataset, offset):
            stages = {
                role: [
                    search(f"{dataset}-{role}", present, offset)
                    for present in conditions
                ]
                for role, conditions in (
                    ("fit", (True,)),
                    ("calibration", (True, False)),
                    ("test", (True, False)),
                )
            }
            return stages, {"one": stages["test"]}

        datasets = ("photobook", "wiki", "nus", "persuasion")
        measured = {k: observations(k, i) for i, k in enumerate(datasets)}
        changed = measured | {"wiki": observations("wiki", 40)}
        with patch.object(study, "_measure", side_effect=[measured, changed]):
            original = study.evaluate({k: [] for k in datasets})
            revised = study.evaluate({k: [] for k in datasets})
        fold = original["folds"]["wiki"]
        self.assertEqual(
            fold["policy_sha256"], revised["folds"]["wiki"]["policy_sha256"]
        )
        self.assertNotEqual(
            original["folds"]["nus"]["model"], revised["folds"]["nus"]["model"]
        )
        for target, result in original["folds"].items():
            self.assertEqual(set(result["sources"]), set(datasets) - {target})
            self.assertEqual(
                "photobook_frozen" in result["test"], target != "photobook"
            )
        counts = original["all_datasets"]["gate"]
        self.assertEqual(counts["correct_leads"]["gained"], 0)
        self.assertEqual(counts["transitions"]["present_attempted"], 4)
        self.assertEqual(
            original["outside_photobook"]["gate"]["transitions"]["absent_attempted"], 3
        )
