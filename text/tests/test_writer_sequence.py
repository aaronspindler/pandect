from datetime import UTC, datetime, timedelta
from unittest import TestCase

from text.analysis.writer_sequence import SequenceMessage, compare_sequence
from text.tests.test_writing_match import message

START = datetime(2026, 2, 1, 12, tzinfo=UTC)
CHAT = "same chat"


def sequence(seed, *, capitals=True, day=None, chat=CHAT):
    words = message(seed, capitals=capitals).split()
    return [
        SequenceMessage(
            " ".join(words[i : i + 18]),
            chat,
            START + timedelta(days=day, minutes=i) if day is not None else None,
        )
        for i in (0, 18)
    ]


def confirmed():
    histories = {"Alex": [], "Jordan": []}
    for day in range(5):
        histories["Alex"].extend(sequence(day, day=day))
        histories["Jordan"].extend(sequence(10 + day, capitals=False, day=day))
    histories["Alex"].extend(sequence(20, day=5, chat="other"))
    return histories


class WriterSequenceTests(TestCase):
    def test_known_context_both_directions_and_candidate_order(self):
        for capitals, expected in [(True, "Alex"), (False, "Jordan")]:
            for reverse in [False, True]:
                with self.subTest(expected=expected, reverse=reverse):
                    histories = confirmed()
                    if reverse:
                        histories = dict(reversed(histories.items()))
                    sample = sequence(100, capitals=capitals, day=100)
                    result = compare_sequence(sample, histories, CHAT)
                    self.assertEqual(result["status"], "supported")
                    self.assertEqual(result["leader_id"], expected)
                    self.assertEqual(result["sample_words"], 36)
                    self.assertEqual(result["version"], "writer-sequence-v1")
                    self.assertEqual(result, compare_sequence(sample, histories, CHAT))
                    for i, row in enumerate(result["rows"]):
                        self.assertEqual(row["trials"], 4)
                        self.assertEqual(row["test_conversations"], 1)
                        self.assertEqual(row["profile_messages"], 2)
                        self.assertEqual(row[("favors_first", "favors_second")[i]], 4)
                        self.assertEqual(
                            row["as_strong"], 4 if row["person_id"] == expected else 0
                        )

    def test_references_outside_unrelated_or_unknown_sample_chat_have_no_validation(
        self,
    ):
        for context in ["another chat", "other", None]:
            with self.subTest(context=context):
                result = compare_sequence(
                    sequence(70, chat=context), confirmed(), context
                )
                self.assertEqual(result["status"], "descriptive")
                self.assertEqual(result["leader_id"], "Alex")
                self.assertEqual(result["rows"][1]["trials"], 0)

    def test_both_need_comparable_sequences_and_consistent_classification(self):
        histories = confirmed()
        # Remove all comparable tests from Alex while keeping the out-of-chat profile.
        histories["Alex"] = [m for m in histories["Alex"] if m.conversation != CHAT]
        result = compare_sequence(sequence(70), histories, CHAT)
        self.assertEqual(result["status"], "descriptive")
        self.assertEqual([row["trials"] for row in result["rows"]], [0, 4])
        # Introduce mistaken matches from Jordan in independently held out periods.
        histories = confirmed()
        histories["Jordan"][6:] = sequence(80, day=3) + sequence(81, day=4)
        result = compare_sequence(sequence(70), histories, CHAT)
        self.assertEqual(result["status"], "descriptive")
        self.assertEqual(result["leader_id"], "Alex")
        jordan = result["rows"][1]
        self.assertEqual(
            (jordan["favors_first"], jordan["favors_second"], jordan["as_strong"]),
            (2, 2, 2),
        )

    def test_at_strength_rate_must_favor_the_leader_with_unequal_totals(self):
        histories = confirmed()
        histories["Alex"].extend(sequence(85, day=6) + sequence(87, day=5))
        # Alex is correctly recognized in all trials, but most caps patterns are
        # slightly weaker than the query. Jordan has one equally strong false match.
        for i, m in enumerate(histories["Alex"]):
            if m.conversation == CHAT and m.occurred_at.day not in (1, 2, 3):
                histories["Alex"][i] = SequenceMessage(
                    m.body[:1].lower() + m.body[1:], CHAT, m.occurred_at
                )
        histories["Jordan"][-2:] = sequence(86, day=4)
        histories["Jordan"].extend(sequence(88, capitals=False, day=5))
        result = compare_sequence(sequence(70), histories, CHAT)
        alex, jordan = result["rows"]
        self.assertEqual((alex["as_strong"], alex["trials"]), (1, 5))
        self.assertEqual((jordan["as_strong"], jordan["trials"]), (1, 4))
        self.assertEqual(result["status"], "descriptive")
        self.assertIn("did not occur more", result["reason"])

    def test_duplicate_and_shuffled_references_cannot_create_a_trial(self):
        histories = confirmed()
        duplicate = histories["Alex"][0]
        histories["Alex"].append(
            SequenceMessage(duplicate.body.swapcase(), CHAT, START + timedelta(days=20))
        )
        result = compare_sequence(sequence(70), histories, CHAT)
        self.assertEqual(
            result["rows"][0]["source_states"].count("overlapping_wording"), 2
        )
        for writer in histories:
            histories[writer].reverse()
        shuffled = compare_sequence(sequence(70), histories, CHAT)
        for row in shuffled["rows"]:
            row["source_states"].reverse()
        self.assertEqual(shuffled, result)

    def test_repeating_one_short_query_message_does_not_supply_more_words(self):
        short = sequence(80)[0]
        result = compare_sequence([short, short, short], confirmed(), CHAT)
        self.assertEqual(result["sample_words"], 18)
        self.assertEqual(result["status"], "inconclusive")

    def test_never_splits_one_exchange_into_several_test_trials(self):
        histories = confirmed()
        for person, messages in histories.items():
            histories[person] = [
                SequenceMessage(m.body, m.conversation, START + timedelta(minutes=i))
                for i, m in enumerate(messages)
            ]
        result = compare_sequence(sequence(90), histories, CHAT)
        self.assertEqual(result["status"], "descriptive")
        self.assertEqual([r["trials"] for r in result["rows"]], [0, 0])

    def test_sample_message_count_word_count_and_dated_periods_must_match(self):
        query = sequence(80)
        for test_query, undated in [
            ([SequenceMessage(" ".join(m.body for m in query), CHAT, None)], False),
            (sequence(80) + sequence(83), False),
            (query, True),
        ]:
            with self.subTest(messages=len(test_query), undated=undated):
                histories = confirmed()
                if undated:
                    histories["Jordan"] = [
                        SequenceMessage(m.body, CHAT, None) for m in histories["Jordan"]
                    ]
                result = compare_sequence(test_query, histories, CHAT)
                self.assertEqual(result["status"], "descriptive")
                self.assertEqual(result["rows"][1]["trials"], 0)

    def test_quoted_insufficient_tied_and_unfamiliar_writing(self):
        histories = confirmed()
        for query in [
            [SequenceMessage("ok thanks", None, None)],
            [SequenceMessage("> " + message(70), CHAT, None)],
            [],
        ]:
            result = compare_sequence(query, histories, CHAT)
            self.assertEqual(result["status"], "inconclusive")
            self.assertIsNone(result["leader_id"])
        tied = compare_sequence(
            sequence(100), {"A": sequence(2), "B": sequence(12)}, CHAT
        )
        self.assertEqual(tied["status"], "inconclusive")
        self.assertIsNone(tied["leader_id"])
        midpoint = compare_sequence(
            sequence(75)[:1] + sequence(76, capitals=False)[1:], histories, CHAT
        )
        self.assertEqual(midpoint["status"], "inconclusive")
        self.assertIn("almost equally close to both writers", midpoint["reason"])
        query = [SequenceMessage(message(100).replace(",", "!"), None, None)]
        result = compare_sequence(query, histories, None)
        self.assertEqual(result["status"], "inconclusive")
        self.assertIn("outside", result["reason"])

    def test_copied_fragments_disputed_period_and_undated_samples(self):
        histories = confirmed()
        query = sequence(100, day=4)
        fragment = " ".join(query[0].body.split()[:5])
        histories["Alex"] += [
            SequenceMessage(fragment.lower(), "other", None),
            SequenceMessage("> " + message(30), CHAT, None),
        ]
        result = compare_sequence(query, histories, CHAT)
        self.assertEqual(
            result["rows"][0]["source_states"][-2:],
            ["overlapping_wording", "no_usable_words"],
        )
        for row in result["rows"]:
            self.assertEqual(row["source_states"].count("disputed_period"), 2)
            self.assertEqual(row["trials"], 3)
        short_query = SequenceMessage(
            " ".join(histories["Jordan"][0].body.split()[2:7]), CHAT, None
        )
        result = compare_sequence([*sequence(80), short_query], histories, CHAT)
        self.assertEqual(result["rows"][1]["source_states"][0], "overlapping_wording")

    def test_requires_two_independently_usable_references(self):
        result = compare_sequence(
            sequence(70), {"A": sequence(1), "B": sequence(1)}, CHAT
        )
        self.assertEqual(result["status"], "inconclusive")
        self.assertIsNone(result["leader_id"])
        self.assertEqual([r["messages"] for r in result["rows"]], [0, 0])
