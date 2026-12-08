from collections import Counter
from types import SimpleNamespace

from django.test import SimpleTestCase

from scripts.evaluate_conversation_writer_ranking import (
    _context_counts,
    _results,
    _rosters,
    _two_contexts,
    _writer_outcomes,
    evaluate,
    trial_inputs,
)
from text.tests.test_pair_training import corpus


class ConversationWriterRankingBenchmarkTests(SimpleTestCase):
    def test_reference_control_keeps_whole_games_and_is_blind_to_roster_order(self):
        rows = [
            SimpleNamespace(author=author, conversation=c, recipient=c, turn=t)
            for author, games in (("a", "wxyz"), ("b", "x"))
            for c in games
            for t in range(3)
        ]
        kept = _two_contexts(rows, 1729)
        self.assertEqual(kept, list(reversed(_two_contexts(rows[::-1], 1729))))
        self.assertEqual(Counter(r.author for r in kept), {"a": 6, "b": 3})
        self.assertEqual(
            set(Counter((r.author, r.conversation) for r in kept).values()), {3}
        )
        self.assertEqual(
            [r for r in kept if r.author == "a"],
            _two_contexts([r for r in rows if r.author == "a"], 1729),
        )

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

    def test_old_absent_lead_and_lost_correct_lead_are_counted_on_same_query(self):
        report = {
            "probability": None,
            "comparison": {"status": "too_close", "leaders": [], "weight_stable": True},
            "ranked": [{"person_id": "other", "combined_rank": 1}],
        }
        counts, ranks = Counter(), []
        _results(report, "absent", counts, ranks)
        self.assertEqual(counts["stable_wrong"], 1)
        self.assertEqual(counts["named_wrong"], 0)
        self.assertEqual(ranks, [])
        _results(report, "other", counts, ranks)
        self.assertEqual(counts["correct_lost"], 1)
        report["comparison"].update(status="closest", leaders=["other"])
        _results(report, "other", counts, ranks)
        self.assertEqual(counts["correct_retained"], 1)
        self.assertEqual(counts["correct_new"], 0)

    def test_fixed_roster_replaces_only_the_donor(self):
        authors = tuple("abcdefgh")
        present, absent = _rosters(authors, "e", 4, 1729)
        self.assertEqual(len(present), 4)
        self.assertEqual(len(absent), 4)
        self.assertEqual(set(present) - set(absent), {"e"})
        self.assertEqual(len(set(absent) - set(present)), 1)
        self.assertEqual(_rosters(authors, "e", 4, 1729), (present, absent))
        with self.assertRaises(ValueError):
            _rosters(authors, "e", 8, 1729)

    def test_report_counts_only_rankable_writers_and_contributing_source_topics(self):
        def example(author, topic, event=None):
            return SimpleNamespace(author=author, topic=topic, event=event)

        report = {
            "probability": None,
            "comparison": {
                "status": "closest",
                "weight_stable": True,
                "leaders": ["other"],
            },
            "ranked": [
                {"person_id": "other", "combined_rank": 1},
                {"person_id": "self", "combined_rank": 2},
            ],
            "sample_source_ids": ["s"],
            "reference_source_ids": ["a", "b", "c"],
        }
        search = dict(
            donor="self",
            present=True,
            requested_roster="all",
            report=report,
            documents={
                "s": example("self", "garden", "event"),
                "a": example("other", "garden"),
                "b": example("self", "work"),
                "c": example("unranked", "garden", "event"),
            },
        )
        counts = Counter()
        _context_counts(search, counts)
        self.assertEqual(counts["named_wrong_writer_shares_topic"], 1)
        self.assertEqual(counts["rankable_with_other_writer_same_event"], 0)
        self.assertEqual(counts["rankable_with_donor_cross_topic_reference"], 1)
        writers = _writer_outcomes([search, search])
        self.assertEqual(writers[0]["writers_with_named_wrong"], 1)
        self.assertEqual(writers[0]["writers"], 1)

    def test_synthetic_ranking_withholds_accuracy(self):
        data = corpus()
        for row in data["documents"]:
            row["recipient"] = "recipient-" + row["topic"]
        result = evaluate(data, roster_sizes=(2,), challengers=True)
        self.assertIsNone(result["probability"])
        self.assertNotIn("challengers", result)
        self.assertNotIn("writer_outcomes", result)
        self.assertEqual(len(result["trials"]), 16)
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
