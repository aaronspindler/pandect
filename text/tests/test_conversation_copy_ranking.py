from collections import Counter
from unittest.mock import patch

from django.test import SimpleTestCase

from core.analysis.errors import AnalysisError
from text.analysis.full_writing_score import score_full_writing
from text.tests.test_writing_match import message

A = "one two three four five six seven eight"
B = "azure lime crimson peach orange violet maroon gray"
C = "red birch green fir black spruce yellow cedar"


class ConversationCopyRankingTests(SimpleTestCase):
    def rank(self, samples, references, *, paste="", evidence=None):
        bodies = {}
        inputs = []
        for role, originals in (("sample", samples), ("reference", references)):
            for key, writer, context, body in originals:
                bodies[key] = body
                inputs.append(
                    dict(
                        id=key,
                        writer=writer,
                        context=[context],
                        writing_type="Messages",
                        attribution="recorded",
                        writing_role=role,
                    )
                )
        for row in inputs:
            if evidence and row["id"] in evidence:
                row.update(kind="email", evidence_id=evidence[row["id"]])
        scope = dict(
            masked_names=[],
            candidates=Counter(ref[1] for ref in references),
            sample_count=len(samples),
            pasted_text=paste,
        )
        with patch(
            "text.analysis.full_writing_score.reopen_writing_sources",
            lambda case, rows: ((row, bodies[row["id"]]) for row in rows),
        ):
            return score_full_writing(None, scope, inputs, lambda value: None)[
                "full_writing_search"
            ]

    def test_reference_context_omissions_compare_with_unchanged_competitors(self):
        refs = [
            (f"candidate-{i}", "candidate", f"thread-{i:02}", message(i))
            for i in range(10)
        ]
        refs += [
            ("same-thread", "candidate", "thread-00", message(10)),
            ("other", "other", "elsewhere", message(44, capitals=False)),
        ]
        sample = message(100)
        report = self.rank([], refs, paste=sample)
        self.assertEqual(report["nearest_id"], "candidate")
        checks = report["comparison"]["reference_omissions"]
        self.assertEqual((checks["tested_contexts"], checks["total_contexts"]), (8, 10))
        self.assertEqual(
            checks["retained"] + checks["lost"] + checks["insufficient"], 8
        )
        self.assertEqual(checks["omissions"][0]["source_id"], "candidate-0")
        self.assertEqual(checks["omissions"][-1]["source_id"], "candidate-9")
        for trial in checks["omissions"]:
            (context,) = trial["context"]
            remaining = [r for r in refs if (r[1], r[2]) != ("candidate", context)]
            rerun = self.rank([], remaining, paste=sample)
            candidate = next(
                r for r in rerun["ranked"] if r["person_id"] == "candidate"
            )
            for method, gap in trial["method_gaps"].items():
                self.assertAlmostEqual(gap, candidate["method_scores"][method]["gap"])
            self.assertEqual(
                trial["status"],
                "retained" if rerun["nearest_id"] == "candidate" else "lost",
            )

    def test_single_reference_context_cannot_establish_omission_stability(self):
        refs = [
            ("a", "a", "one", message(1)),
            ("b", "b", "two", message(2, capitals=False)),
        ]
        report = self.rank([], refs, paste=message(100))
        checks = report["comparison"]["reference_omissions"]
        self.assertEqual(
            (checks["retained"], checks["lost"], checks["insufficient"]), (0, 0, 1)
        )
        self.assertEqual(checks["omissions"][0]["method_gaps"], {})

    def test_unanimous_leader_can_depend_on_a_specific_context(self):
        refs = [
            (f"a{i}", "a", f"context-a{i}", message(i, capitals=i < 2))
            for i in range(3)
        ] + [
            (f"b{i}", "b", f"context-b{i}", message(11 + i, capitals=i < 3))
            for i in range(5)
        ]
        report = self.rank([], refs, paste=message(42))
        self.assertEqual(report["nearest_id"], "a")
        checks = report["comparison"]["reference_omissions"]
        self.assertEqual(
            (checks["retained"], checks["lost"], checks["insufficient"]), (1, 2, 0)
        )
        self.assertEqual(
            [o["source_id"] for o in checks["omissions"] if o["status"] == "lost"],
            ["a0", "a1"],
        )

    def test_transitive_groups_across_contexts_and_questioned_variants(self):
        samples = [
            ("s1", "q", "first", A),
            ("s2", "q", "next", A + " " + B),
            ("s3", "q", "last", B),
        ]
        refs = [
            ("r1", "x", "one", B + " " + C),
            ("r2", "y", "two", C),
            ("r3", "x", "one", message(1)),
            ("r4", "x", "two", message(1) + " " + message(2)),
            ("r5", "x", "three", message(2)),
            ("r6", "y", "two", message(3)),
            ("r7", "x", "one", message(3).swapcase()),
        ]
        report = self.rank(samples, refs)
        self.assertEqual(report["sample_source_ids"], ["s1"])
        self.assertEqual(report["reference_source_ids"], ["r3"])
        self.assertEqual(report["sample_copy_count"], 2)
        self.assertEqual(report["sample_words"], 8)
        self.assertEqual(report["sample_used"], 1)
        rows = {r["person_id"]: r for r in report["excluded"]}
        self.assertEqual(rows["x"]["copy_count"], 2)
        self.assertEqual(rows["x"]["sample_overlap_count"], 1)
        self.assertEqual(rows["y"]["sample_overlap_count"], 1)
        self.assertEqual(rows["x"]["ambiguous_count"], 1)
        self.assertEqual(rows["y"]["ambiguous_count"], 1)
        groups = {row["representative"]: row for row in report["copy_groups"]}
        self.assertEqual(groups["s1"]["sample_ids"], ["s1", "s2", "s3"])
        self.assertEqual(groups["r1"]["reference_ids"], ["r1", "r2"])
        self.assertIn(groups["r1"]["sample_ids"][0], ["s2", "s3"])
        self.assertEqual(groups["r6"]["reason"], "multiple_writers")
        self.assertEqual(groups["r3"]["reference_ids"], ["r3", "r4", "r5"])
        self.assertIsNone(report["probability"])
        self.assertTrue(report["probability_reason"])

    def test_quoted_words_and_exclusion_boundaries_do_not_link_originals(self):
        samples = [
            (
                "q",
                "q",
                "first",
                'one two three four "quoted words" five six seven eight'
                f"\n> {B}\n-- \n{C}",
            )
        ]
        refs = [
            ("r1", "a", "ref", A),
            ("r2", "a", "ref", B),
            ("r3", "a", "ref", C),
            ("r4", "a", "ref", "two three four five"),  # short copy across quote
            ("r5", "a", "ref", "one two three four"),
        ]
        report = self.rank(samples, refs)
        self.assertEqual(report["sample_words"], 8)
        self.assertEqual(report["reference_source_ids"], ["r1", "r2", "r3", "r4"])
        empty = self.rank([], refs, paste=f"> {A}\n-- \n{B}")
        self.assertEqual(empty["sample_used"], 0)
        self.assertEqual(empty["inspection_sample_ids"], [])
        self.assertFalse(empty["ranked"])

    def test_exclusion_does_not_invent_a_forwarded_header_at_a_segment_start(self):
        report = self.rank(
            [],
            [("r", "w", "ref", message(3))],
            paste='"quoted"begin forwarded message:\nsix retained words still count',
        )
        self.assertEqual(report["sample_words"], 8)
        self.assertEqual(report["sample_used"], 1)

    def test_text_exclusions_trace_to_exact_crlf_paste_and_unscored_reference(self):
        paste = "📍 Start.\r\n> Quoted reply\r\nMore.\r\n-- \r\nsignature"
        quoted = "> Only a quote\r\n"
        report = self.rank(
            [],
            [
                ("ref", "a", "q", quoted),
                ("usable", "a", "q", message(1)),
            ],
            paste=paste,
        )
        excluded = report["text_exclusions"]
        self.assertEqual(set(excluded), {"paste", "ref"})
        self.assertEqual(
            [paste[row["start"] : row["end"]] for row in excluded["paste"]],
            ["> Quoted reply\r\n", "-- \r\nsignature"],
        )
        self.assertIn("signature", excluded["paste"][1]["reason"].lower())
        self.assertEqual(excluded["ref"][0]["start"], 0)
        self.assertEqual(excluded["ref"][0]["end"], len(quoted))
        self.assertNotIn("ref", report["reference_source_ids"])
        with patch("text.analysis.writing_copy_index.MAX_RESULT_BYTES", 50):
            with self.assertRaises(AnalysisError) as failure:
                self.rank([], [("ref", "a", "q", quoted)], paste=paste)
        self.assertEqual(failure.exception.code, "result_limit")

    def test_inspection_counts_distinct_originals_for_attributed_slices(self):
        samples = [("s1", "q", "q", message(1)), ("s2", "q", "q", message(2))]
        refs = [("r1", "w", "r", message(3)), ("r2", "w", "r", message(4))]
        report = self.rank(
            samples,
            refs,
            evidence={
                "s1": "sample-email",
                "s2": "sample-email",
                "r1": "reference-email",
                "r2": "reference-email",
            },
        )
        self.assertEqual(report["sample_used"], 2)
        self.assertEqual(report["inspection_sample_ids"], ["s1"])
        self.assertEqual(report["sample_inspection_eligible"], 1)
        self.assertEqual(report["ranked"][0]["messages"], 2)
        self.assertEqual(report["ranked"][0]["inspection_ids"], ["r1"])
        self.assertEqual(report["ranked"][0]["inspection_eligible"], 1)

    def test_spread_selection_uses_only_independent_exact_size_eligible_originals(self):
        refs = [(str(i), "x", "main", message(i)) for i in range(25)] + [
            ("rare", "x", "separate", message(30)),
            ("long", "x", "separate", "wonderful " * 700),
            ("variant", "x", "another", message(3) + " copied"),
        ]
        report = self.rank([], refs, paste=message(40))
        row = report["ranked"][0]
        self.assertEqual(report["inspection_sample_ids"], ["paste"])
        self.assertEqual(report["sample_inspection_eligible"], 1)
        self.assertEqual(row["inspection_eligible"], 26)
        self.assertEqual(row["messages"], 27)
        self.assertEqual(len(row["inspection_ids"]), 8)
        self.assertEqual(row["inspection_ids"][0], "0")
        self.assertIn("24", row["inspection_ids"])
        self.assertIn("rare", row["inspection_ids"])
        self.assertNotIn("long", row["inspection_ids"])
        self.assertNotIn("variant", row["inspection_ids"])
        self.assertIn("long", report["reference_source_ids"])
        self.assertEqual(self.rank([], refs, paste=message(40)), report)

    def test_copy_index_capacity_stops_instead_of_returning_partial_coverage(self):
        refs = [(str(i), "w", "thread", message(i)) for i in range(180)]
        with patch("text.analysis.writing_copy_index.COPY_INDEX_BYTES", 32 * 1024):
            with self.assertRaises(AnalysisError) as failure:
                self.rank([], refs, paste=message(900))
        self.assertEqual(failure.exception.code, "source_material_limit")

    def test_long_original_weight_saturates_and_duplicate_reference_cannot_change_score(
        self,
    ):
        sample = message(100)
        refs = [
            ("a1", "a", "one", message(1)),
            ("a2", "a", "one", message(2, capitals=False)),
            ("b1", "b", "other", message(4)),
        ]
        initial = self.rank([], refs, paste=sample)
        much_longer = refs.copy()
        much_longer[0] = ("a1", "a", "one", (message(1) + " ") * 100)
        extended = self.rank([], much_longer, paste=sample)
        duplicate = self.rank(
            [], refs + [("copy", "a", "novel", message(1))], paste=sample
        )
        rows = [
            next(row for row in r["ranked"] if row["person_id"] == "a")
            for r in (initial, extended, duplicate)
        ]
        self.assertEqual(rows[0]["distance"], rows[1]["distance"])
        self.assertGreater(rows[1]["words"], 3000)
        self.assertEqual(rows[0]["method_scores"], rows[2]["method_scores"])
        self.assertEqual(rows[2]["messages"], 2)
        self.assertEqual(rows[2]["copy_count"], 1)
