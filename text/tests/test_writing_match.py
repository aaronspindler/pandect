import random
from unittest import TestCase

from text.analysis.writing_match import compare_writing


def message(seed, *, capitals=True):
    """Vary wording order independently of the measured habits and topic."""
    words = (
        "oak elm ash pine maple cedar birch spruce willow poplar alder holly "
        "lake bay sea pond marsh creek river brook falls basin coast shore "
        "clay mud ice rock stone sand chalk gravel moss grass leaf fern"
    ).split()
    random.Random(seed).shuffle(words)
    if capitals:
        words = [word.capitalize() for word in words]
        for index in range(2, len(words), 3):
            words[index] += ","
    return " ".join(words)


def compare_in_distinct_threads(query, references):
    return compare_writing(
        query,
        {
            key: [((key, i), body) for i, body in enumerate(bodies)]
            for key, bodies in references.items()
        },
    )


class WritingMatchTests(TestCase):
    def test_held_out_known_samples_separate_writing_habits_on_the_same_topic(self):
        references = {
            "oak": [message(i) for i in range(5)],
            "elm": [message(i, capitals=False) for i in range(10, 15)],
        }
        result = compare_in_distinct_threads(message(20), references)
        self.assertEqual(result["status"], "supported")
        self.assertEqual(result["leader_id"], "oak")
        first, second = result["rows"]
        self.assertEqual(first["distance"], 0)
        self.assertGreater(second["distance"], 1)
        self.assertEqual((first["words"], first["messages"]), (180, 5))
        self.assertEqual(
            (first["correct"], first["trials"], first["selected_trials"]), (5, 5, 5)
        )
        self.assertEqual(first["features"][0]["sample"], 100)
        self.assertEqual(first["features"][0]["reference"], 100)
        self.assertEqual(second["features"][0]["reference"], 0)

    def test_confidence_counts_other_senders_who_rank_first_for_leader(self):
        result = compare_in_distinct_threads(
            message(30),
            {
                "oak": [message(i) for i in range(4)],
                "elm": [message(i, capitals=False) for i in range(5, 8)]
                + [message(25)],
            },
        )
        first, second = result["rows"]
        self.assertEqual((first["correct"], first["selected_trials"]), (4, 5))
        self.assertEqual((second["correct"], second["trials"]), (3, 4))
        self.assertEqual(result["leader_id"], "oak")

    def test_wrong_sender_predictions_withhold_the_lead(self):
        result = compare_in_distinct_threads(
            message(60),
            {
                "oak": [message(i) for i in range(4)],
                "elm": [message(i, capitals=False) for i in range(10, 13)]
                + [message(i) for i in range(13, 16)],
            },
        )
        best = result["rows"][0]
        self.assertEqual(best["person_id"], "oak")
        self.assertEqual((best["correct"], best["selected_trials"]), (4, 7))
        self.assertIsNone(result["leader_id"])
        self.assertIn("consistently distinguish", result["reason"])

    def test_feature_ties_and_unfamiliar_styles_have_no_leader(self):
        first = [message(i) for i in range(4)]
        query = message(80)
        tied = compare_in_distinct_threads(
            query, {"oak": first, "elm": [message(i) for i in range(4, 8)]}
        )
        self.assertIsNone(tied["leader_id"])
        self.assertEqual(tied["rows"][0]["distance"], tied["rows"][1]["distance"])
        self.assertEqual(tied["rows"][0]["selected_trials"], 0)
        unknown = query.replace(",", "!")
        outside = compare_in_distinct_threads(
            unknown,
            {
                "oak": first,
                "elm": [message(i, capitals=False) for i in range(4, 8)],
            },
        )
        self.assertIsNone(outside["leader_id"])
        self.assertIn("farther", outside["reason"])

    def test_paste_copies_duplicates_and_cross_person_overlap_are_omitted(self):
        query = message(80)
        copy = " ".join(query.split()[4:16]).upper()
        shared = message(55)
        unique = message(21)
        result = compare_in_distinct_threads(
            query,
            {
                "oak": [
                    query,
                    copy,
                    " ".join(query.split()[:5]),
                    shared,
                    unique,
                    unique.lower(),
                ],
                "elm": ["intro " + shared, message(42, capitals=False)],
            },
        )
        rows = {row["person_id"]: row for row in result["rows"]}
        self.assertEqual(
            (rows["oak"]["messages"], rows["oak"]["omitted_copies"]), (1, 5)
        )
        self.assertEqual(
            (rows["elm"]["messages"], rows["elm"]["omitted_copies"]), (1, 1)
        )
        self.assertIsNone(result["leader_id"])
        self.assertEqual(rows["oak"]["trials"], 0)

    def test_quoted_writing_and_repeated_word_samples_are_insufficient(self):
        for query in (
            "> " + message(55) + "\n“" + message(57) + "”\nCafé can’t wait.",
            " ".join(["hello"] * 60),
        ):
            with self.subTest(query=query[:12]):
                result = compare_in_distinct_threads(query, {"oak": [message(1)]})
                self.assertEqual(result["status"], "insufficient")
                self.assertLess(result["sample_unique"], 12)
                self.assertIn("30 usable words", result["reason"])
                self.assertIsNone(result["leader_id"])

    def test_one_eligible_person_retains_comparison_without_attribution(self):
        result = compare_in_distinct_threads(
            message(80),
            {
                "oak": [message(1)],
                "elm": ["only a few words"],
            },
        )
        self.assertEqual([row["person_id"] for row in result["rows"]], ["oak"])
        self.assertEqual(result["excluded"][0]["person_id"], "elm")
        self.assertIsNone(result["leader_id"])
        self.assertEqual(result["rows"][0]["trials"], 0)

    def test_no_small_or_oversized_groups_count_as_validation(self):
        result = compare_in_distinct_threads(
            message(80),
            {
                "oak": [message(1) + " " + message(2)] * 3,
                "elm": [message(i, capitals=False) for i in range(3, 7)],
            },
        )
        first, second = result["rows"]
        self.assertEqual((first["trials"], second["trials"]), (0, 4))
        self.assertIsNone(result["leader_id"])

    def test_disjoint_short_messages_combine_into_full_trials_with_bounded_count(self):
        def snippets(seed, caps):
            bodies = []
            for i in range(seed, seed + 12):
                words = message(i, capitals=caps).split()
                bodies.extend([(i, " ".join(words[:18])), (i, " ".join(words[18:]))])
            return bodies

        result = compare_writing(
            message(200),
            {
                "oak": snippets(0, True),
                "elm": snippets(12, False),
            },
        )
        self.assertEqual(result["leader_id"], "oak")
        self.assertEqual(
            [(r["trials"], r["correct"]) for r in result["rows"]], [(8, 8), (8, 8)]
        )

    def test_holdout_keeps_short_messages_when_the_oldest_message_overflows(self):
        result = compare_writing(
            message(80) + " four more distinct tokens",
            {
                "oak": [
                    ("mixed length", " ".join(["alpha"] * 40)),
                    (
                        "mixed length",
                        " ".join(["bravo citrus dawn flute iris jade"] * 3),
                    ),
                    (
                        "mixed length",
                        " ".join(["kite linen marble navy orbit quartz"] * 4),
                    ),
                    ("training", message(1)),
                ],
                "elm": [("separate", message(3, capitals=False))],
            },
        )
        oak = next(row for row in result["rows"] if row["person_id"] == "oak")
        self.assertEqual(oak["trials"], 2)

    def test_single_or_unknown_conversation_has_similarity_without_confidence(self):
        for context in ("one chat", None):
            with self.subTest(context=context):
                result = compare_writing(
                    message(80),
                    {
                        "oak": [(context, message(i)) for i in range(5)],
                        "elm": [
                            (context, message(i, capitals=False)) for i in range(10, 15)
                        ],
                    },
                )
                self.assertEqual(result["nearest_id"], "oak")
                self.assertIsNone(result["leader_id"])
                self.assertEqual([r["trials"] for r in result["rows"]], [0, 0])

    def test_training_removes_entire_shared_thread_for_every_candidate(self):
        result = compare_writing(
            message(80),
            {
                "oak": [
                    (key, message(i))
                    for i, key in enumerate(("shared", "work", "home", "travel"))
                ],
                "elm": [("shared", message(i, capitals=False)) for i in range(10, 15)]
                + [(None, message(18, capitals=False))],
            },
        )
        self.assertEqual(result["nearest_id"], "oak")
        self.assertIsNone(result["leader_id"])
        # Testing the shared thread would leave Elm without any known context
        # after that conversation is removed. The unknown message cannot fill it.
        self.assertEqual([row["trials"] for row in result["rows"]], [3, 0])

    def test_overlapping_short_reference_omitted_with_per_message_reasons(self):
        shared = message(30)
        result = compare_writing(
            message(80),
            {
                "oak": [
                    ("one", " ".join(shared.split()[4:10])),
                    ("two", "> quoted only"),
                    ("three", message(15)),
                ],
                "elm": [("four", shared)],
            },
        )
        self.assertEqual(
            result["rows"][0]["source_states"],
            ["overlapping_wording", "no_usable_words", "used"],
        )

    def test_unknown_context_cannot_move_a_candidate_into_a_supported_lead(self):
        words = message(80).split()
        query = " ".join(
            word if i < 12 else word.lower().rstrip(",") for i, word in enumerate(words)
        )
        result = compare_writing(
            query,
            {
                "oak": [(i, message(i)) for i in range(4)]
                + [(None, message(i, capitals=False)) for i in range(4, 12)],
                "elm": [(i, message(i, capitals=False)) for i in range(20, 24)],
            },
        )
        self.assertEqual(result["nearest_id"], "oak")
        self.assertEqual(result["rows"][0]["correct"], 4)
        self.assertIsNone(result["leader_id"])
        self.assertIn("known conversations", result["reason"])
