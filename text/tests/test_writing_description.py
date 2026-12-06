from types import SimpleNamespace
from uuid import uuid4

from django.template.loader import render_to_string
from django.test import SimpleTestCase

from text.analysis.profile_reader import writing_profile


class WritingDescriptionTests(SimpleTestCase):
    def report(self, data, *, kinds=("text-message",)):
        run = SimpleNamespace(
            pk=uuid4(),
            inputs=[{"kind": kind} for kind in kinds],
            operation="style_profiles",
            status=data.get("outcome", "complete"),
        )
        return writing_profile(SimpleNamespace(pk=uuid4()), run, data, [], {})

    def test_description_connects_cadence_punctuation_and_recurring_wording(self):
        profile = self.report(
            {
                "metrics": {
                    "sources_usable": 8,
                    "mean_message_words": 7.5,
                    "mean_sentence_words": 6,
                },
                "items": [
                    {"label": "Punctuation", "values": {"!": 9, ".": 5}},
                    {
                        "label": "Capitalization",
                        "values": {"letters": 160, "uppercase_letters": 160},
                    },
                    {"label": "Greeting", "text": "HEY"},
                    {"label": "Sign-off", "text": "CHEERS"},
                    {"label": "Abbreviations", "values": {"fyi": 2, "brb": 1}},
                ],
            }
        )
        html = render_to_string(
            "text/writing_profile.html", {"writing_profile": profile}
        )
        self.assertIn("How the sample reads", html)
        self.assertIn("Sentences are brief on average (6 words).", html)
        self.assertIn(
            "Exclamation marks are the most common punctuation (9 in the sample).", html
        )
        self.assertIn("the greeting “HEY” and the sign-off “CHEERS”", html)
        self.assertIn("Recurring shorthand includes “fyi”.", html)
        self.assertIn("The writing is entirely in capital letters.", html)
        self.assertNotIn("single sentence", html)

    def test_missing_or_insufficient_measurements_do_not_imply_a_style(self):
        metrics = {
            "sources_usable": 4,
            "mean_sentence_words": 7,
            "mean_message_words": 7,
        }
        self.assertIn(
            "Most messages fit into a single sentence.",
            self.report({"metrics": metrics})["description"],
        )
        mixed = self.report({"metrics": metrics}, kinds=("text-message", "text"))
        self.assertNotIn("message", mixed["description"])
        legacy = self.report({"metrics": {"mean_message_words": 50}}, kinds=("text",))
        self.assertIn("50 words per source", legacy["description"])
        self.assertFalse(
            self.report({"outcome": "insufficient", "metrics": metrics})["description"]
        )
        self.assertFalse(
            self.report({"items": [{"label": "Punctuation"}]})["description"]
        )
