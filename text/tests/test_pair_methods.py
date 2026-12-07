import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from text.analysis.pair_linguistics import prepare_document
from text.analysis.pair_methods import (
    _PPM,
    MAX_BUNDLE_DOCS,
    MAX_DOCUMENT_CHARS,
    UNICODE_ALPHABET_SIZE,
    LocalStyleEmbedding,
    PairScorer,
    default_character_model,
    fit_character_model,
)


class CharacterModelTests(SimpleTestCase):
    def test_reloads_training_only_vocabulary_and_smoothed_document_idf(self):
        a = prepare_document("a", "abcde")
        b = prepare_document("b", "abcdz")
        model = fit_character_model([a, b])
        frozen = json.dumps(model)
        scorer = PairScorer(json.loads(frozen))
        self.assertEqual(
            scorer.character_metadata["sha256"],
            PairScorer(model).character_metadata["sha256"],
        )
        modified_model = model | {"idf": [w + 1 for w in model["idf"]]}
        self.assertNotEqual(
            scorer.character_metadata["sha256"],
            PairScorer(modified_model).character_metadata["sha256"],
        )
        self.assertEqual(model["terms"], ["abcd", "bcde", "bcdz"])
        idf = 1 + math.log(3 / 2)
        self.assertEqual(model["idf"], [1, idf, idf])
        actual = scorer.compare(scorer.prepare(a), scorer.prepare(b))
        self.assertAlmostEqual(actual["char_cosine"], 1 / (1 + idf**2))

        unseen = prepare_document("unseen", "🦆🙂☕🦉")
        scores = scorer.compare(scorer.prepare(unseen), scorer.prepare(a))
        self.assertIsNone(scores["char_cosine"])
        self.assertTrue(math.isfinite(scores["ppm_mean"]))
        self.assertEqual(json.dumps(model), frozen)

    def test_case_emoji_paragraph_breaks_and_exclusion_boundaries_survive(self):
        doc = prepare_document(
            "marked",
            "Ab🙂cCUTd\n\nE",
            exclusions=[{"start": 4, "end": 7, "reason": "footer"}],
        )
        self.assertEqual(fit_character_model([doc])["terms"], ["Ab🙂c", "d\n\nE"])
        self.assertEqual(_PPM(doc.segments).events["🙂cd"], 0)

    def test_occurrence_coverage_respects_source_boundaries_and_frozen_vocabulary(self):
        trained = prepare_document("train", "aaaa")
        scorer = PairScorer(fit_character_model([trained]))
        source = prepare_document(
            "mixed",
            "aaaaazzzCUTAAA",
            exclusions=[{"start": 8, "end": 11, "reason": "template"}],
        )
        target = prepare_document("oov", "AAAA")
        short = prepare_document("short", "abc")
        report = scorer.score_bundles([source], [target, short])
        coverage = report["character_coverage"]
        self.assertEqual(
            coverage["left"],
            [
                {
                    "document_id": "mixed",
                    "group_id": "mixed",
                    "matched": 2,
                    "total": 5,
                    "fraction": 0.4,
                }
            ],
        )
        self.assertEqual(
            [(r["matched"], r["total"], r["fraction"]) for r in coverage["right"]],
            [(0, 1, 0.0), (0, 0, None)],
        )
        self.assertIsNone(report["scores"]["char_cosine"])

    def test_empty_very_short_and_missing_training_vocabulary(self):
        scorer = PairScorer(default_character_model())
        a = prepare_document("empty", "> only quoted text")
        b = prepare_document("tiny", "ok")
        c = prepare_document("target", "I can't find the note.")
        for doc in (a, b):
            scores = scorer.score_bundles([doc], [c])["scores"]
            self.assertIsNone(scores["char_cosine"])
            self.assertIsNone(scores["ppm_mean"])
        with self.assertRaisesRegex(ValueError, "four-gram"):
            fit_character_model([a, b])

    def test_vocabulary_evaluation_freezes_weights_and_withholds_fixture_metrics(self):
        from text.analysis.pair_corpus import partition, read_examples
        from text.management.commands.evaluate_authorship_vocabulary import evaluate
        from text.tests.test_pair_training import corpus

        fixture = corpus()
        _, examples = read_examples(fixture)
        splits, _ = partition(examples, 73)
        model = fit_character_model(row.document for row in splits["training"])
        expected_hash = PairScorer(model).character_metadata["sha256"]
        report = evaluate(fixture, 73, 8)
        self.assertEqual(report["models"]["training"]["sha256"], expected_hash)
        self.assertEqual(
            report["models"]["training"]["held_out_documents"], len(splits["test"])
        )
        self.assertEqual(
            report["models"]["training"]["total_occurrences"],
            report["models"]["bundled"]["total_occurrences"],
        )
        trials = report["held_out_trials_by_documents_per_side"]
        self.assertGreater(trials["1"]["common_pairs"], 0)
        self.assertEqual(trials["8"]["common_pairs"], 0)
        self.assertEqual(
            trials["1"]["common_pair_raw_cosine_roc_auc"],
            {"bundled": None, "training": None},
        )


class PairMethodTests(SimpleTestCase):
    def test_directional_ppm_against_hand_computed_probabilities(self):
        model = _PPM(("aaaa",))
        # P("aaaa") = (4/5)(3/4)(2/3)(1/2) = 1/5.
        self.assertAlmostEqual(model.cross_entropy(model), math.log2(5) / 4)
        other = _PPM(("abcabcabc",))
        # "ab" escapes with 1/4. Excluding c, "b" has no symbols left,
        # and the root escapes with 2/(3+3+2). The order -1 alphabet excludes a,b,c.
        self.assertAlmostEqual(
            other._bits("abx"), 4 + math.log2(UNICODE_ALPHABET_SIZE - 3)
        )

    def test_pair_order_exchanges_only_directional_entropies(self):
        scorer = PairScorer(default_character_model())
        left = [
            prepare_document("a", "I'll take the earlier train."),
            prepare_document("b", "I'm still here. Just let me know."),
        ]
        right = [prepare_document("c", "CAN WE LEAVE AFTER LUNCH?")]
        result = scorer.score_bundles(left, right)
        forward = result["scores"]
        backward = scorer.score_bundles(right, left)["scores"]
        self.assertNotEqual(forward["ppm_a_to_b"], forward["ppm_b_to_a"])
        self.assertEqual(forward["ppm_a_to_b"], backward["ppm_b_to_a"])
        self.assertEqual(forward["ppm_b_to_a"], backward["ppm_a_to_b"])
        for key in ("ppm_mean", "ppm_difference", "char_cosine", "style_distance"):
            self.assertAlmostEqual(forward[key], backward[key])
        self.assertEqual(len(result["document_pairs"]), 2)

    def test_one_long_document_and_repeated_document_get_bounded_influence(self):
        a = prepare_document("a", "I will leave by ten.")
        b = prepare_document("b", "I will come by then.")
        long = prepare_document("long", "AAAA BBBB " * 400)
        c = prepare_document("c", "I will stay until ten.")
        duplicate = prepare_document("copy", long.text)
        model = fit_character_model([a, b, long, c])
        scorer = PairScorer(model)
        result = scorer.score_bundles([a, b, long, duplicate], [c])
        rows = result["document_pairs"]
        self.assertEqual(len(rows), 4)
        self.assertFalse(rows[-1]["included_in_summary"])
        self.assertEqual(result["coverage"]["char_cosine"], 3)
        measured = sorted(row["scores"]["char_cosine"] for row in rows[:3])
        self.assertEqual(result["scores"]["char_cosine"], measured[1])
        self.assertEqual(
            result["scores"], scorer.score_bundles([a, b, long], [c])["scores"]
        )

    def test_lightly_edited_copies_share_one_vote_and_identifiable_omission(self):
        template = (
            "Please check the gate beside the station before you leave the house."
        )
        originals = [
            prepare_document("letter", template),
            prepare_document("note", "A yellow finch landed on my gloves."),
            prepare_document("log", "NO RAIN THIS WEEK. WEATHER CLEAR."),
        ]
        copies = [
            prepare_document(f"variant-{i}", f"{template} {end}")
            for i, end in enumerate(("Thanks!", "Cheers!!", "Many thanks.", "Best."))
        ]
        target = [prepare_document("reference", template.replace("house", "office"))]
        scorer = PairScorer(fit_character_model([*originals, *target]))
        baseline = scorer.score_bundles(originals, target)
        result = scorer.score_bundles([*originals, *copies], target)
        pairs = result["document_pairs"]
        self.assertEqual(len(pairs), 7)
        self.assertTrue(all(row["included_in_summary"] for row in pairs))
        self.assertEqual([row["a_group"] for row in pairs[-4:]], ["letter"] * 4)
        self.assertEqual(result["coverage"]["char_cosine"], 7)
        self.assertEqual(result["group_coverage"]["char_cosine"], 3)
        self.assertEqual(result["group_pair_count"], 3)
        self.assertEqual(
            result["scores"]["char_cosine"], baseline["scores"]["char_cosine"]
        )
        flat_median = sorted(row["scores"]["char_cosine"] for row in pairs)[3]
        self.assertGreater(flat_median, result["scores"]["char_cosine"] + 0.4)

        omissions = result["sensitivity"]["omissions"]
        self.assertEqual(len(omissions), 3)
        letter = next(row for row in omissions if row["group_id"] == "letter")
        self.assertEqual(letter["side"], "left")
        self.assertEqual(
            letter["document_ids"], ["letter", *(doc.id for doc in copies)]
        )
        self.assertEqual(
            letter["scores"], scorer.score_bundles(originals[1:], target)["scores"]
        )
        values = [row["scores"]["char_cosine"] for row in omissions]
        self.assertEqual(
            result["sensitivity"]["ranges"]["char_cosine"],
            {
                "min": min(values),
                "max": max(values),
                "measured": 3,
            },
        )
        reversed_result = scorer.score_bundles(target, [*originals, *copies])
        backward = reversed_result["sensitivity"]["omissions"]
        reverse_letter = next(row for row in backward if row["group_id"] == "letter")
        self.assertEqual(reverse_letter["side"], "right")
        self.assertEqual(
            reverse_letter["scores"]["ppm_a_to_b"], letter["scores"]["ppm_b_to_a"]
        )
        self.assertEqual(
            reverse_letter["scores"]["char_cosine"], letter["scores"]["char_cosine"]
        )

    def test_omission_ranges_with_missing_scores_or_only_one_source_group(self):
        trained = prepare_document("source", "abcde")
        scorer = PairScorer(fit_character_model([trained]))
        measured = prepare_document("covered", "abcd!")
        unseen = prepare_document("unseen", "🐋🐋🐋🐋")
        result = scorer.score_bundles([trained], [measured, unseen])
        sensitivity = result["sensitivity"]
        self.assertEqual(
            [r["scores"]["char_cosine"] for r in sensitivity["omissions"]],
            [None, result["scores"]["char_cosine"]],
        )
        self.assertEqual(sensitivity["ranges"]["char_cosine"]["measured"], 1)
        singleton = scorer.score_bundles([trained], [measured])
        self.assertEqual(singleton["sensitivity"]["omissions"], [])
        self.assertEqual(
            singleton["sensitivity"]["ranges"]["char_cosine"],
            {
                "min": None,
                "max": None,
                "measured": 0,
            },
        )

    def test_rejects_oversize_documents_and_bundles(self):
        scorer = PairScorer(default_character_model())
        a = prepare_document("a", "ok")
        with self.assertRaisesRegex(ValueError, "characters"):
            scorer.prepare(prepare_document("long", "x" * (MAX_DOCUMENT_CHARS + 1)))
        with self.assertRaisesRegex(ValueError, "documents"):
            scorer.score_bundles([a] * (MAX_BUNDLE_DOCS + 1), [a])


class LocalStyleEmbeddingTests(SimpleTestCase):
    def test_only_explicit_snapshot_uses_local_cpu_and_all_chunks(self):
        revision = "a" * 40
        with TemporaryDirectory() as location:
            with self.assertRaisesRegex(ValueError, "snapshot"):
                LocalStyleEmbedding(location, revision)
            snapshot = (
                Path(location)
                / "models--AnnaWegmann--Style-Embedding"
                / "snapshots"
                / revision
            )
            snapshot.mkdir(parents=True)
            model = Mock(max_seq_length=10)
            model.tokenizer.num_special_tokens_to_add.return_value = 2
            model.encode.side_effect = lambda chunks, **kwargs: np.array(
                [[1, 0]] * len(chunks)
            )
            loader = Mock(return_value=model)
            module = SimpleNamespace(SentenceTransformer=loader)
            with patch.dict("sys.modules", {"sentence_transformers": module}):
                embedding = LocalStyleEmbedding(snapshot, revision)
            loader.assert_called_once_with(
                str(snapshot.resolve()),
                device="cpu",
                local_files_only=True,
                trust_remote_code=False,
            )
            input_text = "One🦆🙂long paragraph. Yes!"
            scorer = PairScorer(default_character_model(), embedding=embedding)
            doc = scorer.prepare(prepare_document("one", input_text))
            self.assertEqual(scorer.compare(doc, doc)["embedding_cosine"], 1.0)
            (chunks,), options = model.encode.call_args
            self.assertEqual("".join(chunks), input_text)
            self.assertTrue(all(0 < len(chunk.encode()) <= 8 for chunk in chunks))
            self.assertEqual(options["normalize_embeddings"], True)
