import json
from io import StringIO

from django.core.management import call_command
from django.test import SimpleTestCase

from text.analysis.pair_comparison import compare_documents
from text.analysis.pair_linguistics import LINGUISTIC_VERSION, prepare_document
from text.analysis.pair_methods import METHOD_VERSION, default_character_model
from text.analysis.pair_report import human_report
from text.analysis.pair_training import VERSION
from text.management.commands.compare_authorship import example_manifest, read_bundle


class ComparisonTests(SimpleTestCase):
    def test_offline_example_matches_json_and_reports_opposing_observations(self):
        manifest = example_manifest()
        left, right = (read_bundle(manifest[side]) for side in ("left", "right"))
        result = compare_documents(left, right)
        stdout = StringIO()
        call_command(
            "compare_authorship", "--example", "--format", "json", stdout=stdout
        )
        self.assertEqual(json.loads(stdout.getvalue()), json.loads(json.dumps(result)))
        self.assertIsNone(result["probability"])
        self.assertTrue(result["adequate"])
        self.assertIn("No calibrated model", result["reason"])
        self.assertEqual(result["left"]["documents"][0]["exclusions"][0]["start"], 0)
        self.assertIn("Different usage", human_report(result))
        reversed_result = compare_documents(right, left)
        scores = result["measurements"]["scores"]
        reverse = reversed_result["measurements"]["scores"]
        for key in ("char_cosine", "ppm_mean", "ppm_difference", "style_distance"):
            self.assertAlmostEqual(scores[key], reverse[key])
        self.assertAlmostEqual(scores["ppm_a_to_b"], reverse["ppm_b_to_a"])

    def test_report_groups_the_shared_i_and_preserves_contradictory_choice(self):
        manifest = example_manifest()
        compare = compare_documents(
            *(read_bundle(manifest[s]) for s in ("left", "right"))
        )
        group = next(
            g
            for g in compare["linguistics"]["observation_groups"]
            if "capital.initial" in g["features"]
        )
        self.assertIn("function.i", group["features"])
        report = human_report(compare)
        self.assertEqual(report.count("[inspection-note 37–38]"), 1)
        self.assertIn("93/177", report)
        self.assertIn("84/193", report)
        self.assertIn("can't", report.partition("Different usage")[2])
        self.assertIn("Sparse observation", report)
        self.assertIn("0/2", report)

    def test_empty_oov_and_duplicate_text_cannot_satisfy_adequacy(self):
        good = read_bundle(example_manifest()["left"])
        for text in ("", "☃" * 80, "Hi.", "> Only quoted material."):
            with self.subTest(text=text):
                result = compare_documents(good, [prepare_document("other", text)])
                self.assertIsNone(result["probability"])
                self.assertFalse(result["adequate"])
                self.assertIsNone(result["measurements"]["scores"]["char_cosine"])
        short = "the north west gate can close by seven bring your spare keys today"
        result = compare_documents(
            good, [prepare_document(str(i), short) for i in range(3)]
        )
        self.assertFalse(result["adequate"])
        self.assertGreater(
            result["right"]["words"], result["right"]["source_group_words"]
        )
        self.assertEqual(result["measurements"]["coverage"]["char_cosine"], 1)
        related = [
            prepare_document(str(i), short + suffix)
            for i, suffix in enumerate((" at noon", " in town", " by mail"))
        ]
        self.assertFalse(compare_documents(good, related)["adequate"])

    def test_copy_warning_overrides_caller_independence_claim(self):
        left = read_bundle(example_manifest()["left"])
        result = compare_documents(
            left, [prepare_document("copy", left[0].text)], independent_sources=True
        )
        self.assertIn("share wording", result["reason"])
        self.assertIsNone(result["probability"])

    def test_cross_bundle_copy_blocks_otherwise_eligible_probability(self):
        # A calibrated-path fixture with a known score for independent controls.
        artifact = {
            "version": VERSION,
            "method_version": METHOD_VERSION,
            "linguistic_version": LINGUISTIC_VERSION,
            "character_model": default_character_model(),
            "evaluation": {},
            "corpus": {
                "language": "en",
                "population": "fixture",
                "version": "test",
                "provenance": "verified",
            },
            "model": {
                "validated": True,
                "reason": None,
                "base_rate": 0.5,
                "features": ["char_cosine"],
                "coefficients": [1.0],
                "intercept": 0.0,
                "threshold": 0.8,
                "max_false_match_rate": 0.05,
                "bundle_size": 2,
                "supported_conditions": [
                    {
                        "condition": [["note", "under 100"]] * 2,
                        "word_ranges": [[30, 99]] * 2,
                    }
                ],
            },
        }
        options = dict(
            artifact=artifact,
            independent_sources=True,
            homogeneous_bundles=True,
            language="en",
            population="fixture",
            genres=("note", "note"),
        )
        manifest = example_manifest()
        left, right = (read_bundle(manifest[side]) for side in ("left", "right"))

        def doc(identifier, text, omit=None):
            exclusions = []
            if omit:
                i = text.index(omit)
                exclusions = [{"start": i, "end": i + len(omit), "reason": "footer"}]
            return prepare_document(identifier, text, exclusions=exclusions)

        control = compare_documents(
            [*left, doc("a", "Red jug")], [*right, doc("b", "A blue car")], **options
        )
        self.assertIsNotNone(control["probability"])
        for a, b, expected in (
            (
                doc("a", "Red jug X was empty.", "X"),
                doc("b", "RED JUG Y WAS EMPTY!", "Y"),
                ["Red jug", "RED JUG"],
            ),
            (doc("a", "👋!!X", "X"), doc("b", "👋!!Y", "Y"), ["👋!!", "👋!!"]),
            (doc("a", "FirstLast", "Last"), doc("b", "FirstLast", "First"), []),
        ):
            with self.subTest(a=a.text, b=b.text):
                result = compare_documents([*left, a], [*right, b], **options)
                self.assertTrue(result["adequate"])
                self.assertIsNone(result["probability"])
                self.assertIn("independent passages", result["reason"])
                (caution,) = [
                    c
                    for c in result["linguistics"]["cautions"]
                    if c.get("blocks_calibration")
                ]
                self.assertEqual(caution["document_ids"], ["a", "b"])
                self.assertEqual([ex["text"] for ex in caution["examples"]], expected)
                for sample, ex in zip((a, b), caution["examples"], strict=False):
                    self.assertEqual(ex["document_id"], sample.id)
                    self.assertTrue(
                        any(
                            lo <= ex["start"] < ex["end"] <= hi
                            for lo, hi in sample.ranges
                        )
                    )
