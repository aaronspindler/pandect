from collections import Counter
from types import SimpleNamespace

from django.test import SimpleTestCase

from scripts.evaluate_conversation_writer_ranking import (
    _results,
    evaluate,
    trial_inputs,
)
from text.tests.test_pair_training import corpus


class ConversationWriterRankingBenchmarkTests(SimpleTestCase):
    def test_samples_one_conversation_and_holds_out_linked_sources_for_all_donors(self):
        def message(key, author, context):
            return SimpleNamespace(
                document=SimpleNamespace(id=key),
                author=author,
                conversation=context,
                recipient=context,
            )

        rows = [
            message("c", "a", "busy"),
            message("b", "a", "busy"),
            message("a", "a", "busy"),
            message("d", "a", "another"),
            message("e", "b", "linked"),
            message("f", "b", "independent"),
            message("g", "busy", "reciprocal"),
        ]
        rows[-1].recipient = "a"
        groups = dict(a=0, b=0, c=0, d=1, e=0, f=2, g=3)
        sample, references = trial_inputs(rows, groups, "a", 2)
        self.assertEqual([r.document.id for r in sample], ["a", "c"])
        self.assertEqual([r.document.id for r in references], ["d", "f"])
        self.assertEqual(trial_inputs(rows, groups, "a", 4), ([], []))

    def test_stable_leader_with_donor_absent_is_counted(self):
        report = {
            "comparison": {"status": "closest", "leaders": ["other"]},
            "ranked": [{"person_id": "other", "combined_rank": 1}],
        }
        counts, ranks = Counter(), []
        _results(report, "absent", counts, ranks)
        self.assertEqual(counts, {"closest": 1, "first_wrong": 1, "stable_wrong": 1})
        self.assertEqual(ranks, [])

    def test_synthetic_ranking_withholds_accuracy(self):
        data = corpus()
        for row in data["documents"]:
            row["recipient"] = "recipient-" + row["topic"]
        result = evaluate(data)
        self.assertIsNone(result["probability"])
        self.assertEqual(len(result["trials"]), 8)
        self.assertGreater(result["trials"][0]["rankable"], 0)
        for trial in result["trials"]:
            self.assertEqual(
                trial["attempted"],
                trial["too_few_originals"] + trial["unavailable"] + trial["rankable"],
            )
            self.assertEqual(trial["probability_given"], 0)
            self.assertEqual(
                trial["probability_null"], trial["rankable"] + trial["unavailable"]
            )
            self.assertNotIn("stable_correct", trial)
