from django.test import SimpleTestCase

from text.analysis.authorship_features import (
    METHODS,
    WriterProfile,
    WritingAggregate,
    WritingMeasurer,
    rank_author_methods,
    rank_authors,
)
from text.analysis.authorship_ranking import combine_author_ranks


def reports(*rankings):
    return {
        method: {
            "ranked": [
                {"person_id": person, "distance": 100 - score, "style_match": score}
                for person, score in rows
            ],
            "reason": "The writing can be ranked.",
            "excluded": [],
            "status": "inconclusive",
        }
        for method, rows in zip(METHODS, rankings, strict=True)
    }


class AuthorshipRankingTests(SimpleTestCase):
    def test_equal_weight_leader_changes_when_methods_are_reweighted(self):
        result = combine_author_ranks(
            reports(
                [("a", 99), ("b", 98), ("c", 97)],
                [("c", 60), ("a", 59), ("b", 58)],
                [("c", 96), ("b", 95), ("a", 94)],
            )
        )

        self.assertEqual(
            result["comparison"], {"status": "too_close", "leaders": ["c"]}
        )
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["nearest_id"], "c")
        self.assertEqual(
            [(row["person_id"], row["combined_rank"]) for row in result["ranked"]],
            [("c", 1), ("a", 2), ("b", 3)],
        )
        self.assertAlmostEqual(result["ranked"][0]["average_rank"], 5 / 3)
        self.assertEqual(
            result["ranked"][0]["method_scores"]["writing_habits"],
            {"score": 97, "rank": 3},
        )

    def test_agreement_has_a_leader_even_when_rounding_hides_the_gaps(self):
        result = combine_author_ranks(
            reports(
                [("a", 98.0004), ("b", 98.0003)],
                [("a", 61.0004), ("b", 61.0003)],
                [("a", 96.0004), ("b", 96.0003)],
            )
        )

        self.assertEqual(result["comparison"], {"status": "closest", "leaders": ["a"]})
        self.assertEqual([row["average_rank"] for row in result["ranked"]], [1, 2])
        self.assertEqual(
            [
                row["method_scores"]["writing_habits"]["score"]
                for row in result["ranked"]
            ],
            [98.0, 98.0],
        )

    def test_equal_scores_take_the_middle_position_and_combined_ties_share_rank(self):
        result = combine_author_ranks(
            reports(
                [("a", 98.0), ("b", 98.0 - 5e-13), ("c", 97)],
                [("a", 62), ("b", 61), ("c", 60)],
                [("b", 96), ("a", 95), ("c", 94)],
            )
        )

        self.assertEqual(
            result["comparison"], {"status": "too_close", "leaders": ["a", "b"]}
        )
        self.assertIsNone(result["nearest_id"])
        self.assertTrue(result["full_sample_tied"])
        self.assertEqual([row["combined_rank"] for row in result["ranked"]], [1, 1, 3])
        self.assertEqual(
            [
                row["method_scores"]["writing_habits"]["rank"]
                for row in result["ranked"]
            ],
            [1.5, 1.5, 3],
        )

    def test_incomplete_rows_keep_their_scores_without_a_combined_rank(self):
        result = combine_author_ranks(
            reports(
                [("b", 99), ("a", 98)],
                [("a", 61), ("b", 59)],
                [("a", 96)],
            )
        )

        self.assertEqual(result["comparison"], {"status": "unavailable", "leaders": []})
        self.assertEqual([row["person_id"] for row in result["ranked"]], ["b", "a"])
        for row in result["ranked"]:
            self.assertIsNone(row["combined_rank"])
            self.assertIsNone(row["average_rank"])
        self.assertEqual(set(result["ranked"][0]["method_scores"]), set(METHODS[:2]))

    def test_streamed_profiles_keep_the_single_method_scores_for_the_same_inputs(self):
        words = (
            "Can you bring the paper and leave it next to the window? "
            "I think we can go tomorrow if you would like me to drive. "
            "Please call before coming home because there are several stops to make."
        )
        measurer = WritingMeasurer()
        sample = WritingAggregate()
        sample.add(measurer.measure(words))
        profile = WriterProfile()
        profile.add_group(sample)
        profiles = {"writer": profile, "insufficient": WriterProfile()}

        self.assertEqual(
            rank_author_methods(sample, iter(profiles.items())),
            {
                method: rank_authors(sample, profiles, method=method)
                for method in METHODS
            },
        )
