from hashlib import sha256

from django.test import SimpleTestCase

from text.analysis.pair_linguistics import (
    copy_groups,
    linguistic_report,
    prepare_document,
    reference_prevalence,
    style_distance,
)


def findings(a, b, **kwargs):
    return {
        row["feature"]: row for row in linguistic_report(a, b, **kwargs)["findings"]
    }


class PairLinguisticTests(SimpleTestCase):
    def test_preserves_native_text_and_boundaries(self):
        text = (
            "🙂 Élan!!\r\n\r\nOn Friday Sam wrote:\r\n> QUOTED forever\r\n"
            "My colour.\r\n-- \r\nNAME"
        )
        doc = prepare_document("msg", text)
        self.assertEqual(doc.text, text)
        self.assertEqual(doc.summary()["sha256"], sha256(text.encode()).hexdigest())
        self.assertEqual(doc.segments[0], "🙂 Élan!!\r\n\r\n")
        self.assertIn("My colour.\r\n", doc.segments)
        self.assertEqual(doc.words, 3)
        self.assertEqual(doc.style["punctuation.exclamation"].count, 1)
        self.assertEqual(doc.style["capital.all"].count, 0)
        self.assertEqual(len(doc.exclusions), 3)
        for start, end in doc.ranges:
            self.assertIn(text[start:end], doc.segments)

    def test_identical_punctuation_only_messages_are_one_source_group(self):
        samples = [prepare_document(str(i), "👋!!") for i in range(3)]
        self.assertEqual(copy_groups(samples), [0, 0, 0])
        row = findings(samples, [prepare_document("reply", "Good!!")])[
            "punctuation.exclamation"
        ]
        self.assertEqual(row["left"]["distinct_source_groups_with_feature"], 1)
        self.assertEqual(len(row["left"]["examples"]), 1)

    def test_context_groups_and_repeated_passages(self):
        left = [
            prepare_document(
                "a",
                "> Omitted text.\r\nI can’t open the north door before the bell rings.",
            ),
            prepare_document(
                "copy", "I can’t open the north door before the bell rings. Extra."
            ),
            prepare_document("new", "Next day. I can't touch the second switch!"),
        ]
        right = [prepare_document("b", "I cannot start. I cannot stop.")]
        report = linguistic_report(left, right)
        rows = {r["feature"]: r for r in report["findings"]}
        examples = rows["contraction.can't"]["left"]["examples"]
        self.assertEqual([ex["group_id"] for ex in examples], ["a", "new"])
        self.assertEqual(examples[0]["before"], "I ")
        self.assertEqual(examples[1]["after"], " touch the second switch!")
        self.assertEqual(
            rows["contraction.can't"]["right"]["example"]["text"], "cannot"
        )
        for ex in examples:
            doc = next(doc for doc in left if doc.id == ex["document_id"])
            self.assertEqual(doc.text[ex["start"] : ex["end"]], ex["text"])
            self.assertNotIn("Omitted", ex["before"])
        groups = report["observation_groups"]
        keys = [key for group in groups for key in group["features"]]
        self.assertCountEqual(keys, rows)

    def test_forwarded_quoted_and_supplied_material(self):
        text = 'One "spoken words" two. Footer!\n----- Forwarded Message -----\nOLD'
        start = text.index("Footer")
        doc = prepare_document(
            "d",
            text,
            exclusions=[{"start": start, "end": start + 7, "reason": "boilerplate"}],
        )
        self.assertEqual(doc.words, 2)
        self.assertEqual(len(doc.exclusions), 3)
        self.assertEqual(doc.style["punctuation.exclamation"].count, 0)
        self.assertIn("boilerplate", [e["reason"] for e in doc.exclusions])
        for value in doc.style.values():
            if value.occurrence:
                start, end = value.occurrence
                self.assertTrue(any(a <= start < end <= b for a, b in doc.ranges))

    def test_opportunities_examples_and_distributions(self):
        left = prepare_document("a", "We can’t. CANNOT, cannot! COLOUR??")
        right = prepare_document("b", "Cannot. We cannot. Color.")
        choice = left.style["contraction.can't"]
        self.assertEqual((choice.count, choice.denominator), (1, 3))
        self.assertEqual(left.style["word_length.medium"].count, 4)
        self.assertEqual(left.style["sentence_length.short"].count, 3)
        self.assertEqual(left.style["punctuation.question"].denominator, 4)
        self.assertEqual(left.style["capital.all"].count, 2)
        row = findings([left], [right])["contraction.can't"]
        self.assertEqual(row["relevance"], "difference")
        for side, example_text, occurred, doc in (
            ("left", "can’t", True, left),
            ("right", "Cannot", False, right),
        ):
            ex = row[side]["example"]
            self.assertEqual(ex["text"], example_text)
            self.assertEqual(ex["is_occurrence"], occurred)
            self.assertEqual(doc.text[ex["start"] : ex["end"]], ex["text"])
        self.assertTrue(row["sparse"])
        self.assertTrue(row["model_input"])
        self.assertEqual(row["distinctiveness"], "Distinctiveness is unknown.")
        self.assertEqual(style_distance(left, right), style_distance(right, left))

    def test_independent_documents_and_reference_writers(self):
        repeated = "I can’t paint that brick wall during rain. I can’t."
        a = [prepare_document("a", repeated), prepare_document("a-copy", repeated)]
        b = [
            prepare_document("b", "I can’t help now, it rains."),
            prepare_document("c", "They can’t wait."),
        ]
        other = {
            "w1": [prepare_document("x", "Cannot wait. I can't walk.")],
            "w2": [prepare_document("y", "Cannot come.")],
            "no-opportunity": [prepare_document("z", "Already there.")],
        }
        ref = reference_prevalence(other)
        result = linguistic_report(a, b, reference=ref)
        row = next(f for f in result["findings"] if f["feature"] == "contraction.can't")
        self.assertEqual(row["relevance"], "match")
        self.assertEqual(row["left"]["count"], 4)
        self.assertEqual(row["left"]["documents_with_feature"], 2)
        self.assertEqual(row["left"]["distinct_source_groups_with_feature"], 1)
        self.assertEqual(row["right"]["distinct_source_groups_with_feature"], 2)
        self.assertEqual(row["reference"]["writers_with_feature"], 1)
        self.assertEqual(row["reference"]["writers_with_opportunity"], 2)
        self.assertEqual(row["reference"]["writers_examined"], 3)
        self.assertIn("repeated_document", [c["code"] for c in result["cautions"]])
        both_uncontracted = [prepare_document("d", "I cannot come.")]
        row = findings(both_uncontracted, both_uncontracted, reference=ref)[
            "contraction.can't"
        ]
        self.assertIn("“cannot” among", row["label"])
        self.assertEqual(row["reference"]["writers_with_feature"], 2)
        self.assertEqual(row["left"]["example"]["text"], "cannot")

    def test_duplicate_documents_cannot_flip_observed_linguistic_agreement(self):
        docs = [
            prepare_document("a", "I can’t reach the market."),
            prepare_document("b", "Sam cannot return."),
        ]
        reference = [prepare_document("c", "He can’t swim but she cannot run.")]
        baseline = findings(docs, reference)["contraction.can't"]
        for i in range(2):
            docs.append(prepare_document(f"copy-{i}", docs[0].text))
        repeated = findings(docs, reference)["contraction.can't"]
        self.assertEqual(baseline["relevance"], "match")
        self.assertEqual(repeated["relevance"], baseline["relevance"])
        self.assertEqual(repeated["left"]["balanced_rate"], 0.5)
        self.assertEqual(repeated["left"]["count"], 3)
        self.assertEqual(repeated["left"]["denominator"], 4)
        self.assertEqual(repeated["left"]["source_groups_with_opportunity"], 2)

    def test_sparse_warnings_survive_eight_copies_on_either_side(self):
        for copies in (1, 8):
            with self.subTest(copies=copies):
                sides = [
                    [prepare_document(f"{side}-{i}", body) for i in range(copies)]
                    for side, body in (
                        ("A", "I can’t reach the market in time."),
                        ("B", "I can't find the right key in my bag."),
                    )
                ]
                report = linguistic_report(*sides)
                self.assertIn("sparse", [c["code"] for c in report["cautions"]])
                row = next(
                    f for f in report["findings"] if f["feature"] == "contraction.can't"
                )
                self.assertTrue(row["sparse"])
                for side in (row["left"], row["right"]):
                    self.assertEqual(side["count"], copies)
                    self.assertEqual(side["denominator"], copies)
                    self.assertEqual(side["grouped_count"], 1)
                    self.assertEqual(side["grouped_opportunities"], 1)

    def test_copy_and_topic_cautions_have_exact_originals(self):
        phrase = "Eight red jugs stood beside the yellow door"
        a = prepare_document("a", "Good morning. " + phrase + " today.")
        b = prepare_document("b", "Aha! " + phrase.upper() + "!")
        result = linguistic_report([a], [b])
        cautions = {r["code"]: r for r in result["cautions"]}
        for code in ("shared_wording", "shared_vocabulary"):
            for doc, ex in zip((a, b), cautions[code]["examples"], strict=True):
                self.assertEqual(doc.id, ex["document_id"])
                self.assertEqual(doc.text[ex["start"] : ex["end"]], ex["text"])
        self.assertEqual(cautions["shared_wording"]["examples"][0]["text"], phrase)
        split = a.text.index("stood")
        a = prepare_document(
            "a",
            a.text,
            exclusions=[
                {"start": split, "end": split + 5, "reason": "marked boilerplate"}
            ],
        )
        self.assertNotIn(
            "shared_wording",
            [r["code"] for r in linguistic_report([a], [b])["cautions"]],
        )

    def test_copy_groups_join_a_chain_without_bridging_excluded_text(self):
        first = "Eight red jugs stood beside the yellow door"
        second = "A blue ribbon lay beneath the metal stairs"
        docs = [
            prepare_document("a", first),
            prepare_document("b", first.upper() + ". " + second),
            prepare_document("c", second),
            prepare_document(
                "d",
                "A blue ribbon lay > beneath the metal stairs",
                exclusions=[{"start": 18, "end": 19, "reason": "gap"}],
            ),
        ]
        a, b, c, d = copy_groups(docs)
        self.assertEqual(a, b)
        self.assertEqual(b, c)
        self.assertNotEqual(c, d)

    def test_same_original_with_different_exclusions_cites_intersection(self):
        text = "Red blue green"
        a, b = [
            prepare_document(
                key, text, exclusions=[{"start": start, "end": end, "reason": "marked"}]
            )
            for key, start, end in (("left-doc", 0, 4), ("right-doc", 8, 14))
        ]
        self.assertEqual(copy_groups([a, b]), [0, 0])
        for left, right in ((a, b), (b, a)):
            cautions = linguistic_report([left], [right])["cautions"]
            (copy,) = [c for c in cautions if c.get("blocks_calibration")]
            self.assertEqual(copy["document_ids"], [left.id, right.id])
            self.assertEqual([ex["text"] for ex in copy["examples"]], ["blue"] * 2)

    def test_empty_and_invalid_inputs(self):
        empty = prepare_document("q", "> only a reply\n")
        parsed = prepare_document("p", "Really?!")
        self.assertFalse(empty.words)
        self.assertIsNone(style_distance(empty, parsed))
        self.assertEqual(linguistic_report([empty], [parsed])["findings"], [])
        with self.assertRaises(ValueError):
            prepare_document(
                "d", "hi", exclusions=[{"start": False, "end": 2, "reason": "template"}]
            )
        with self.assertRaises(ValueError):
            linguistic_report([parsed, parsed], [empty])
