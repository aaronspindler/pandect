from types import SimpleNamespace

from django.test import SimpleTestCase

from scripts.diagnose_writer_ranking import summarize
from text.analysis.authorship_features import METHODS


class WriterRankingDiagnosisTests(SimpleTestCase):
    def paired_searches(self):
        donor = "questioned-account"
        competitor = "additional-account"
        docs = {
            "q": SimpleNamespace(author=donor, topic="query-domain"),
            "d": SimpleNamespace(author=donor, topic="other-domain"),
            "c": SimpleNamespace(author=competitor, topic="query-domain"),
        }

        def row(person, rank):
            return {
                "person_id": person,
                "combined_rank": rank,
                "method_scores": {m: {"rank": rank} for m in METHODS},
                "available": 8,
                "messages": 7,
                "conversations": 2,
            }

        def trial(requested, present, people, leader):
            return {
                "requested_roster": requested,
                "present": present,
                "size": 8,
                "donor": donor,
                "roster": [r["person_id"] for r in people],
                "documents": docs,
                "report": {
                    "sample_words": 41,
                    "ranked": people,
                    "excluded": [],
                    "sample_source_ids": ["q"],
                    "reference_source_ids": ["d", "c"],
                    "comparison": {
                        "status": "closest" if leader else "too_close",
                        "leaders": [leader] if leader else [],
                        "reason_code": "unanimous" if leader else "rank_tie",
                    },
                },
            }

        return [
            trial("all", True, [row(competitor, 1), row(donor, 2)], None),
            trial("all", False, [row(competitor, 1), row("rival", 2)], None),
            trial(4, True, [row(donor, 1), row("rival", 2)], donor),
            trial(8, True, [row(donor, 1), row(competitor, 1)], None),
        ]

    def test_displacement_preserves_references_and_counts_one_trial(self):
        result = summarize(self.paired_searches())
        stats = result["by_size"][0]
        self.assertEqual(stats["donor_combined_rank"], {2: 1})
        self.assertEqual(stats["counts"]["wrong_unique_first"], 1)
        self.assertEqual(stats["counts"]["absent_unique_first"], 1)
        self.assertEqual(stats["counts"]["absent_named"], 0)
        self.assertEqual(
            stats["counts"]["raw_character_leader_has_same_topic_reference"], 1
        )
        self.assertEqual(stats["counts"]["donor_has_same_topic_reference"], 0)
        self.assertEqual(
            stats["donor_method_ranks"]["writing_habits"]["top_three_by_midrank"], 1
        )
        paired = result["small_correct_to_full"][4]
        self.assertEqual(paired["small_correct"], 1)
        self.assertEqual(paired["new_writer_outranks_donor"], 1)
        self.assertEqual(paired["same_donor_references"], 1)
        self.assertFalse(result["small_correct_to_full"][8])

    def test_lost_coverage_and_tied_first_are_distinct_outcomes(self):
        searches = self.paired_searches()
        report = searches[0]["report"]
        report["ranked"][1]["combined_rank"] = 1
        result = summarize(searches)
        row = result["by_size"][0]
        self.assertEqual(row["counts"]["donor_unique_first"], 0)
        self.assertEqual(row["donor_first_decisions_including_ties"], {"rank_tie": 1})
        self.assertEqual(result["small_correct_to_full"][4]["still_unique_first"], 0)
        searches[0]["report"] = None
        result = summarize(searches)
        self.assertEqual(result["by_size"][0]["counts"]["too_few_originals"], 1)
        self.assertEqual(result["small_correct_to_full"][4]["full_donor_unranked"], 1)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            summarize(searches + searches)
