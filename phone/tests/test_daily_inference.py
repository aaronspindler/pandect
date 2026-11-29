"""Daily summaries retain exact selected-message sources and sender roles."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from django.test import SimpleTestCase

from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from phone.analysis.daily import analyze_day


def message(source_id, sender, body):
    return Source(
        source_id, "text-message", SimpleNamespace(sender_id=sender, body=body)
    )


def citation(source_id, quote, **position):
    return {"source_id": source_id, "quote": quote, **position}


def response(summary, reference, *sentiments):
    return {
        "summary": summary,
        "citations": [reference],
        "sentiments": [
            {"sender_id": sender, "label": label, "citations": list(sources)}
            for sender, label, sources in sentiments
        ],
    }


class DailyInferenceTests(SimpleTestCase):
    def test_validates_exact_citations_and_retains_one_label_per_sender(self):
        thanks = message("one", "a", "Thanks for moving the pickup. Pickup at 6?")
        reply = message("two", "b", "Pickup at 6.")
        anchor = citation("one", "Thanks for moving the pickup.")
        infer = Mock(
            return_value=response(
                "They confirmed the pickup.\n It is set for 6.",
                citation("two", "Pickup at 6."),
                ("a", "positive", [anchor]),
                ("b", "neutral", [citation("two", "Pickup at 6.")]),
            )
        )

        result = analyze_day([thanks, reply], infer=infer)

        self.assertEqual(result["outcome"], "complete")
        self.assertEqual(
            result["summary"], "They confirmed the pickup. It is set for 6."
        )
        self.assertEqual(result["sentiments"], {"a": "positive", "b": "neutral"})
        self.assertCountEqual(
            result["anchors"],
            [
                {"source_id": "one", "start": 0, "end": len(anchor["quote"])},
                {"source_id": "two", "start": 0, "end": len(reply.text)},
            ],
        )
        sent = json.loads(infer.call_args.args[0].split("\nMessages:\n", 1)[1])
        self.assertEqual([item["source_id"] for item in sent], ["one", "two"])

    def test_rejects_other_sources_and_other_senders_citations(self):
        messages = [message("one", "a", "Thanks!"), message("two", "b", "At six.")]
        for reference, code in [
            (citation("other-day", "Thanks!"), "model_citation_source"),
            (citation("two", "At six."), "model_citation_source"),
            (citation("one", "Thank you!"), "model_quote_mismatch"),
        ]:
            with self.subTest(code=code, reference=reference):
                infer = Mock(
                    return_value=response(
                        "They discussed a time.",
                        citation("two", "At six."),
                        ("a", "positive", [reference]),
                        ("b", "unclear", []),
                    )
                )
                with self.assertRaises(AnalysisError) as error:
                    analyze_day(messages, infer=infer)
                self.assertEqual(error.exception.code, code)

    def test_rejects_unsupported_duplicate_and_missing_sentiment_labels(self):
        messages = [message("one", "a", "Thanks!"), message("two", "b", "At six.")]
        anchor = citation("one", "Thanks!")
        for judgments in [
            [("a", "appreciative", [anchor]), ("b", "unclear", [])],
            [("a", "unclear", []), ("a", "unclear", [])],
            [("a", "unclear", [])],
        ]:
            with self.subTest(judgments=judgments):
                infer = Mock(
                    return_value=response("A short exchange.", anchor, *judgments)
                )
                with self.assertRaises(AnalysisError) as error:
                    analyze_day(messages, infer=infer)
                self.assertEqual(error.exception.code, "model_result_structure")

    def test_blank_messages_need_no_call_and_get_unclear_for_a_sender(self):
        blank = message("one", "a", " \n ")
        infer = Mock()
        result = analyze_day([blank], infer=infer)
        self.assertEqual(result["outcome"], "insufficient")
        self.assertEqual(result["sentiments"], {"a": "unclear"})
        infer.assert_not_called()

        original = message("two", "b", "Pickup at six.")
        anchor = citation("two", original.text)
        infer.return_value = response(
            "Pickup at six.", anchor, ("b", "neutral", [anchor])
        )
        result = analyze_day([blank, original], infer=infer)
        self.assertEqual(result["sentiments"], {"a": "unclear", "b": "neutral"})

    def test_combines_bounded_chunks_and_keeps_conflicting_tone(self):
        first = message("one", "a", "Thanks!" + "x" * 9_000)
        second = message("two", "a", "This is frustrating." + "x" * 9_000)
        positive = citation("one", "Thanks!")
        negative = citation("two", "This is frustrating.")
        infer = Mock(
            side_effect=[
                response(
                    "The sender expressed thanks.",
                    positive,
                    ("a", "positive", [positive]),
                ),
                response(
                    "The sender expressed frustration.",
                    negative,
                    ("a", "negative", [negative]),
                ),
                {
                    "summary": "The sender thanked them, then voiced frustration.",
                    "sections": [1, 2],
                },
            ]
        )

        result = analyze_day([first, second], infer=infer)

        self.assertEqual(infer.call_count, 3)
        self.assertEqual(result["sentiments"], {"a": "mixed"})
        self.assertEqual(
            result["summary"], "The sender thanked them, then voiced frustration."
        )
        self.assertEqual(
            [anchor["source_id"] for anchor in result["anchors"]], ["one", "two"]
        )
        second_prompt = infer.call_args_list[1].args[0]
        self.assertNotIn("Thanks!", second_prompt)
        self.assertIn("This is frustrating.", second_prompt)

    def test_later_provider_failure_cannot_return_a_partial_summary(self):
        first = message("one", "a", "Thanks!" + "x" * 9_000)
        second = message("two", "b", "At six." + "x" * 9_000)
        reference = citation("one", "Thanks!")
        infer = Mock(
            side_effect=[
                response(
                    "The sender gave thanks.", reference, ("a", "positive", [reference])
                ),
                AnalysisError("gateway_unavailable"),
            ]
        )
        with self.assertRaises(AnalysisError) as error:
            analyze_day([first, second], infer=infer)
        self.assertEqual(error.exception.code, "gateway_unavailable")
        self.assertEqual(infer.call_count, 2)

    def test_neutral_chunk_does_not_erase_expressed_negative_tone(self):
        first = message("one", "a", "At six." + "x" * 9_000)
        second = message("two", "a", "This is frustrating." + "x" * 9_000)
        neutral = citation("one", "At six.")
        negative = citation("two", "This is frustrating.")
        infer = Mock(
            side_effect=[
                response(
                    "The sender gave a time.", neutral, ("a", "neutral", [neutral])
                ),
                response(
                    "The sender voiced frustration.",
                    negative,
                    ("a", "negative", [negative]),
                ),
                {
                    "summary": "The sender gave a time and later voiced frustration.",
                    "sections": [1, 2],
                },
            ]
        )

        self.assertEqual(
            analyze_day([first, second], infer=infer)["sentiments"], {"a": "negative"}
        )

    def test_oversized_inputs_return_disclosed_incomplete_without_transfer(self):
        too_many_messages = [message(str(i), "a", "Okay.") for i in range(501)]
        too_many_characters = [message(str(i), "a", "x" * 13_000) for i in range(5)]
        one_long_message = [message("one", "a", "x" * 16_001)]
        for sources in (too_many_messages, too_many_characters, one_long_message):
            with self.subTest(message_count=len(sources)):
                infer = Mock()
                self.assertEqual(
                    analyze_day(sources, infer=infer),
                    {
                        "outcome": "partial",
                        "reason": "model_content_limit",
                        "summary": "",
                        "sentiments": {},
                        "anchors": [],
                    },
                )
                infer.assert_not_called()
