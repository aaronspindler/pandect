from types import SimpleNamespace

from django.test import SimpleTestCase

from text.analysis.pair_linguistics import prepare_document
from text.analysis.pair_methods import PairScorer, default_character_model
from text.analysis.writer_lead_validation import (
    Match,
    Passages,
    _context_supports,
    _counts,
    _matched_values,
    _strengths,
    _threshold,
    evaluate_challengers,
)


def search(donor, present, person, score, previous=None):
    return {
        "donor": donor,
        "present": present,
        "person": person,
        "score": score,
        "v3": previous,
        "rankable": True,
    }


class WriterLeadValidationTests(SimpleTestCase):
    def test_match_comparable_training_dyads_once(self):
        genres = (("sms",), ("sms",))
        target = Match(genres, (40, 100), ())
        pool = {
            genres: [
                (("a", "b"), Match(genres, (21, 199), (-1,))),
                (("a", "b"), Match(genres, (40, 100), (11,))),
                (("c", "d"), Match(genres, (19, 100), (12,))),
                (("e", "f"), Match(genres, (40, 201), (13,))),
                *((("g", str(i)), Match(genres, (40, 100), (i,))) for i in range(4)),
            ]
        }
        self.assertEqual(_matched_values(pool, target), [[0, 1, 2, 3, 11]])
        self.assertEqual(
            _matched_values(pool, Match((("email",), ("sms",)), (40, 100), ())), []
        )
        pool[genres].pop()
        self.assertEqual(_matched_values(pool, target), [])

    def test_strength_penalizes_a_smaller_gap_and_missing_pair_coverage(self):
        genres = (("sms",), ("sms",))

        def candidate(value, ppm=1):
            return Match(genres, (30, 100), (value, value, value, ppm, ppm, value))

        pool = {genres: [((str(v), "writer"), candidate(v)) for v in range(10)]}
        far = _strengths({"a": candidate(8), "b": candidate(2)}, pool)
        near = _strengths({"a": candidate(8), "b": candidate(7)}, pool)
        self.assertGreater(far["a"][0], near["a"][0])
        sparse = _strengths({"a": candidate(8), "b": candidate(2, None)}, pool)
        self.assertIsNone(sparse["a"][1])
        self.assertIsNotNone(sparse["a"][0])

    def test_numeric_threshold_handles_tied_absent_scores_as_a_group(self):
        absent = [search("a", False, "b", x) for x in (0.5, 0.5, 0.2, 0.1)]
        correct = [search("real", True, "real", x) for x in (0.7, 0.5, 0.4)]
        self.assertEqual(_threshold(absent + correct, 0.25), 0.7)
        self.assertEqual(_threshold(absent + correct, 0.5), 0.4)
        self.assertIsNone(_threshold(absent, 0.25))
        self.assertIsNone(_threshold(correct, 0.25))
        self.assertIsNone(
            _threshold(absent + [search("real", True, "real", 0.1)], 0.25)
        )

    def test_retention_uses_paired_searches_and_counts_abstentions(self):
        trials = [
            search("a", True, "a", 0.9, "a"),
            search("b", True, "b", 0.2, "b"),
            search("c", True, "c", 0.7, "other"),
            search("d", True, "other", 0.9),
            search("e", True, None, None),
        ]
        self.assertEqual(
            _counts(trials, 0.6),
            {
                "attempted": 5,
                "rankable": 5,
                "scored": 4,
                "named": 3,
                "correct": 2,
                "wrong": 1,
                "abstained": 2,
                "v3_correct": 2,
                "correct_retained": 1,
                "correct_lost": 1,
                "correct_new": 1,
            },
        )

    def test_partition_reuse_rejected_even_if_query_lacks_enough_sources(self):
        def trial(roster):
            return {
                "roster": roster,
                "donor": roster[0],
                "report": None,
                "requested_roster": 4,
                "size": 4,
                "present": True,
            }

        with self.assertRaisesMessage(ValueError, "share writers"):
            evaluate_challengers(
                [trial(["a", "b"])], [trial(["c", "d"])], [trial(["e", "b"])]
            )

    def test_context_variant_requires_every_context_and_same_candidate(self):
        check = {"total_contexts": 2, "tested_contexts": 2, "retained": 2}
        report = {"comparison": {"leaders": ["a"], "reference_omissions": check}}
        self.assertTrue(_context_supports(report, "a"))
        self.assertFalse(_context_supports(report, "b"))
        check["retained"] = 1
        self.assertFalse(_context_supports(report, "a"))
        check["tested_contexts"] = check["total_contexts"] = 1
        self.assertFalse(_context_supports(report, "a"))

    def test_challenger_ppm_and_style_match_pairwise_methods(self):
        examples = {
            "a": SimpleNamespace(
                document=prepare_document("a", "Do we have time? I think so.")
            ),
            "b": SimpleNamespace(
                document=prepare_document("b", "I think so! Oh, wait a second.")
            ),
        }
        scorer = PairScorer(default_character_model())
        a, b = [scorer.prepare(ex.document) for ex in examples.values()]
        scores = scorer.compare(a, b)
        pair = Passages()
        expected = tuple(
            -scores[k] for k in ("ppm_mean", "ppm_difference", "style_distance")
        )
        # The offline corpus can annotate topic words. Production search and
        # its passage inspector see the original characters in these positions.
        text = examples["a"].document.text
        examples["a"].document = prepare_document(
            "a",
            text,
            exclusions=[{"start": 0, "end": len(text), "reason": "Topic proxy"}],
        )
        self.assertEqual(pair.measurements(examples, ["a"], ["b"]), expected)
        self.assertEqual(pair.measurements(examples, ["b"], ["a"]), expected)
