from django.test import SimpleTestCase

from text.analysis.authorship_features import (
    GRAM_BUCKETS,
    WriterProfile,
    WritingAggregate,
    WritingMeasurer,
    rank_authors,
)

WRITING = (
    "I walked along the current path and saw a board, willow, duck, bench, "
    "birch and a quiet place where people carry their bags home before dark. "
    "That small bridge leads beside the river."
)


def aggregate(measurer, *originals):
    totals = WritingAggregate()
    for original in originals:
        totals.add(measurer.measure(original))
    return totals


class AuthorshipFeatureTests(SimpleTestCase):
    def test_masks_topic_words_and_keeps_function_words_and_punctuation(self):
        measurer = WritingMeasurer()
        ships = measurer.measure("The boats carried crates, and we waved!")
        cars = measurer.measure("The vans brought parcels, and we cheered!")
        self.assertNotEqual(
            ships.character_counts["character_4gram"],
            cars.character_counts["character_4gram"],
        )
        self.assertEqual(
            ships.character_counts["topic_masked_4gram"],
            cars.character_counts["topic_masked_4gram"],
        )
        self.assertNotEqual(
            ships.character_counts["topic_masked_4gram"],
            measurer.measure(
                "Our boats carried crates, and we waved?"
            ).character_counts["topic_masked_4gram"],
        )
        self.assertTrue(
            all(
                0 <= bucket < GRAM_BUCKETS
                for patterns in ships.character_counts.values()
                for bucket in patterns
            )
        )

    def test_excludes_quote_and_forwarded_words_for_all_methods(self):
        measurer = WritingMeasurer()
        pure = measurer.measure(WRITING)
        history = measurer.measure(
            f"{WRITING}\n> These are not the sender's words!\n"
            "---------- Forwarded message ----------\n"
            "Neither are these anonymous old words in the forwarded email."
        )
        self.assertEqual(pure, history)

    def test_full_history_contributes_with_balanced_contexts(self):
        measurer = WritingMeasurer(methods=("writing_habits",))
        base = aggregate(measurer, WRITING)
        longer = aggregate(measurer, *([WRITING] * 300))
        upper = aggregate(measurer, WRITING.upper())
        first, second = WriterProfile(), WriterProfile()
        for profile, first_group in ((first, base), (second, longer)):
            profile.add_group(first_group)
            profile.add_group(upper)
        self.assertEqual(
            first.vector("writing_habits"), second.vector("writing_habits")
        )
        self.assertEqual(second.passages, 301)
        self.assertEqual(second.words, 301 * base.words)
        self.assertEqual(second.contexts, 2)

    def test_rank_is_descriptive_and_reports_ties_and_insufficient_writing(self):
        measurer = WritingMeasurer()
        sample = aggregate(measurer, WRITING)
        matching, distant, sparse = WriterProfile(), WriterProfile(), WriterProfile()
        matching.add_group(sample)
        distant.add_group(aggregate(measurer, WRITING.upper()))
        sparse.add_group(aggregate(measurer, "Short words here."))
        ranked = rank_authors(
            sample, {"lower": matching, "upper": distant, "few": sparse}
        )
        self.assertEqual(ranked["status"], "inconclusive")
        self.assertEqual(ranked["nearest_id"], "lower")
        self.assertEqual(ranked["ranked"][0]["style_match"], 100)
        self.assertEqual(ranked["excluded"][0]["person_id"], "few")
        tied = rank_authors(sample, {"a": matching, "b": matching})
        self.assertTrue(tied["full_sample_tied"])
        self.assertIsNone(tied["nearest_id"])
        small = rank_authors(aggregate(measurer, "Two words."), {"a": matching})
        self.assertEqual(small["status"], "insufficient")
        self.assertFalse(small["ranked"])
