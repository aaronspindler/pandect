import json
from datetime import UTC, datetime, timedelta
from string import ascii_lowercase

from django.test import SimpleTestCase

from text.analysis.authorship_features import METHODS
from text.analysis.authorship_validation import WritingExample, validate_authorship

ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)


def example(writer, context, prefix, *, channel="message", day=None):
    words = " ".join(prefix + letter for letter in ascii_lowercase) + " and so on then"
    if writer == "upper":
        words = words.upper() + "!"
    if day is not None:
        day = ORIGIN + timedelta(days=day)
    return WritingExample(writer, context, channel, day, words)


class AuthorshipValidationTests(SimpleTestCase):
    def test_release_metrics_omit_case_identifiers_and_keep_absent_controls(self):
        originals = [
            example("lower", "private-alpha", "yarrow"),
            example("upper", "private-alpha", "passage"),
            example("lower", "private-beta", "petals"),
            example("upper", "private-beta", "parked"),
            example("other", "private-gamma", "lemons"),
        ]
        report = validate_authorship(originals, counts=(1, 6))
        actual = report["outcomes"]["held_out_context"]["author_present"]["1"]
        absent = report["outcomes"]["held_out_context"]["author_absent"]["1"]
        too_short = report["outcomes"]["held_out_context"]["author_present"]["6"]
        self.assertEqual(set(actual), set(METHODS))
        self.assertEqual(actual["writing_habits"]["nearest_correct"], 2)
        self.assertEqual(actual["writing_habits"]["nearest_tied"], 2)
        self.assertEqual(actual["writing_habits"]["rankable"], 4)
        self.assertEqual(actual["writing_habits"]["insufficient_reference"], 1)
        self.assertEqual(absent["writing_habits"]["attempted"], 5)
        self.assertEqual(absent["writing_habits"]["nearest_correct"], 0)
        self.assertEqual(too_short["writing_habits"]["too_few_originals"], 5)
        self.assertFalse(report["calibration_supported"])
        self.assertNotIn("private-alpha", json.dumps(report))
        self.assertNotIn("lemonsa", json.dumps(report))

    def test_temporal_trial_uses_earlier_writing_and_reports_separately(self):
        originals = [
            example("lower", "joint", "early", day=0),
            example("upper", "joint", "before", day=0),
            example("lower", "joint", "middle", day=5),
            example("upper", "joint", "during", day=5),
            example("lower", "joint", "later", day=9),
            example("upper", "joint", "after", day=9),
        ]
        report = validate_authorship(originals, counts=(1,))
        metrics = report["outcomes"]
        across = metrics["held_out_context"]["author_present"]["1"]["writing_habits"]
        later = metrics["later_in_context"]["author_present"]["1"]["writing_habits"]
        self.assertEqual(across["insufficient_reference"], 2)
        self.assertEqual(later["nearest_correct"], 2)
        self.assertEqual(later["attempted"], 2)

    def test_different_source_types_and_copies_have_separate_coverage(self):
        copied = example("upper", "different", "before")
        originals = [
            example("lower", "first", "curious"),
            example("upper", "second", "curves"),
            example("lower", "third", "willow", channel="email"),
            example("upper", "fourth", "duck", channel="email"),
            copied,
            WritingExample("other", "pasted", "message", None, copied.body),
        ]
        report = validate_authorship(originals, counts=(1,))
        methods = report["outcomes"]["held_out_source_type"]["author_present"]["1"]
        self.assertEqual(report["inventory"]["copied_originals"], 2)
        self.assertEqual(report["inventory"]["usable_originals"], 4)
        self.assertEqual(methods["writing_habits"]["nearest_correct"], 4)
