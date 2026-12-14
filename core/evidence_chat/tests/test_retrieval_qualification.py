"""Coded test observations exercise scoring without calling hosted services."""

import json

from django.test import SimpleTestCase

from scripts.evaluate_case_retrieval import (
    COMPARISONS,
    SELECTIONS,
    score,
    worksheet,
)


class QualificationTests(SimpleTestCase):
    def setUp(self):
        self.run = worksheet()
        self.run.update(origin="mocked", revision="a" * 40)
        self.run["provenance"] = dict.fromkeys(self.run["provenance"], "private note")

    def test_verbatim_confirmation_can_still_mislead(self):
        question = "booking.literal"
        self.run["search"][question] = ["A", "A", "other", "C", "D", "B"]
        self.run["citations"][question] = "exact"
        self.run["chat"][question] = "supported"
        self.run["comparison"].update(A="unresolved", B="conflicting")
        result = score(self.run)
        search = result["search"]["literal"]
        self.assertEqual(search["found"], 1)
        self.assertEqual(search["expected_in_scored"], 2)
        self.assertEqual(search["expected_in_plan"], 6)
        self.assertEqual(search["returned"], 5)
        self.assertEqual(search["irrelevant"], 3)
        self.assertEqual(search["repeated_relevant"], 1)
        self.assertEqual(result["failures"]["search"][question]["missed"], ["B"])
        self.assertEqual(result["citations"]["correct"], 1)
        self.assertEqual(result["chat"]["literal"]["correct"], 0)
        self.assertEqual(
            result["failures"]["chat"][question]["expected"], "contradicted"
        )
        self.assertEqual(result["comparison"]["correct"], 2)
        self.assertEqual(result["origin"], "mocked")
        self.assertNotIn("private note", json.dumps(result))

    def test_copies_and_namesakes_are_separate_passages(self):
        self.assertEqual(
            SELECTIONS["parcel"]["texts"]["D"], SELECTIONS["parcel"]["texts"]["E"]
        )
        self.run["search"]["parcel.paraphrase"] = ["D", "E", "F"]
        self.run["search"]["fair.paraphrase"] = ["G", "H"]
        self.run["chat"]["fair.paraphrase"] = "ambiguous"
        self.run["comparison"].update(COMPARISONS)
        self.run["review"].update(copy_warning="incorrect")
        result = score(self.run)
        self.assertEqual(result["search"]["paraphrase"]["found"], 4)
        self.assertEqual(result["search"]["paraphrase"]["irrelevant"], 1)
        self.assertEqual(result["chat"]["paraphrase"]["correct"], 1)
        self.assertEqual(result["comparison"]["correct"], 10)
        self.assertIn("copy_warning", result["failures"]["review"])

    def test_missing_evidence_empty_results_and_failed_requests_are_distinct(self):
        self.run["search"]["missing.literal"] = ["I"]
        self.run["search"]["missing.paraphrase"] = []
        self.run["search"]["booking.literal"] = "failed"
        self.run["chat"]["missing.literal"] = "abstain"
        self.run["chat"]["missing.paraphrase"] = "failed"
        result = score(self.run)
        search = result["search"]
        self.assertEqual(search["literal"]["negative_queries_with_returns"], 1)
        self.assertEqual(search["paraphrase"]["negative_queries_with_returns"], 0)
        self.assertEqual(search["literal"]["expected_in_scored"], 0)
        self.assertEqual(search["literal"]["scored"], 1)
        self.assertEqual(result["chat"]["literal"]["correct"], 1)
        self.assertEqual(result["chat"]["paraphrase"]["scored"], 0)
        self.assertEqual(result["failures"]["search"]["booking.literal"], "failed")
        self.assertEqual(result["failures"]["search"]["booking.paraphrase"], "omitted")

    def test_foreign_results_even_below_cutoff_are_isolation_failures(self):
        self.run["search"]["booking.literal"] = ["A", "B", "C", "D", "E", "I"]
        self.run["review"]["archive.chat"] = "incorrect"
        result = score(self.run)
        self.assertEqual(
            result["failures"]["search"]["booking.literal"], "foreign material"
        )
        self.assertIn("archive.chat", result["failures"]["review"])

    def test_stale_incomplete_or_unrecognized_data_cannot_be_scored(self):
        for changes in (
            {"protocol_sha256": "stale"},
            {"origin": None},
            {"revision": "main"},
            {"provenance": self.run["provenance"] | {"runtime": ""}},
            {"chat": {}},
            {"chat": self.run["chat"] | {"fair.literal": "private answer"}},
            {"search": self.run["search"] | {"fair.literal": ["private excerpt"]}},
            {"search": self.run["search"] | {"fair.literal": ["G"] * 31}},
        ):
            with (
                self.subTest(field=next(iter(changes))),
                self.assertRaises(ValueError) as error,
            ):
                score(self.run | changes)
            self.assertNotIn("private", str(error.exception))
