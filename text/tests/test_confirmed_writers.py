import hashlib
import json
from io import BytesIO

from django.test import SimpleTestCase

from scripts.evaluate_confirmed_writers import _pair, _read_corpus, evaluate
from text.analysis.pair_linguistics import prepare_document
from text.tests.test_writing_match import message


def panel():
    """Exercise the verified-manifest branch solely with generated messages."""
    documents = []
    for i, author in enumerate("abc"):
        for j in range(4):
            key = f"{author}{j}"
            body = " ".join(
                message(100 * i + 2 * j + n, capitals=i != 1) for n in range(2)
            )
            if i == 2:
                body = body.replace(",", "")
            documents.append(
                {
                    "id": key,
                    "author": author,
                    "author_reference": "generated-" + key,
                    "role": "reference" if j else "question",
                    "conversation": key,
                    "topic": "trees" if (i + bool(j)) % 2 == 0 else "water",
                    "genre": "lists",
                    "text": body,
                }
            )
    return {
        "population": "Synthetic test",
        "version": "fixture",
        "language": "English",
        "channel": "generated",
        "provenance": "verified",
        "documents": documents,
    }


class ConfirmedWriterTests(SimpleTestCase):
    def test_reads_one_json_manifest_with_a_two_mib_limit(self):
        corpus = panel()
        limit = 2 * 1024 * 1024
        data = json.dumps(corpus).encode().ljust(limit)
        self.assertEqual(_read_corpus(BytesIO(data)), corpus)
        oversized = BytesIO(data + b"  ")
        with self.assertRaisesMessage(ValueError, "exceeds 2 MiB"):
            _read_corpus(oversized)
        self.assertEqual(oversized.tell(), limit + 1)
        for invalid in (b"", b"{", b"{} {}"):
            with self.assertRaises(json.JSONDecodeError):
                _read_corpus(BytesIO(invalid))

    def test_alternative_form_label_and_example_role_survive_without_prose(self):
        left = prepare_document("a", "I cannot visit Northbridge.")
        for form, occurred in (("cannot", True), ("can't", False)):
            with self.subTest(form=form):
                right = prepare_document("b", f"I {form} visit Stonehaven.")
                pair = _pair(left, right)
                row = next(
                    r
                    for r in pair["observations"]
                    if r["feature"] == "contraction.can't"
                )
                self.assertEqual(row["label"], f"“{form}” among “can't” / “cannot”")
                self.assertEqual(row["denominator_label"], "can't / cannot")
                self.assertEqual(row["left"]["count"], int(occurred))
                self.assertEqual(row["left"]["denominator"], 1)
                self.assertEqual(row["left"]["example"], [2, 8])
                self.assertIs(row["left"]["is_occurrence"], occurred)
                self.assertNotIn("Northbridge", json.dumps(pair))

    def test_replays_separate_rosters_and_keeps_only_traceable_measurements(self):
        corpus = panel()
        report = evaluate(corpus)
        self.assertEqual(report["search_version"], "4")
        self.assertEqual(len(report["trials"]), 12)
        for cell in report["counts"]["short"].values():
            self.assertEqual(cell, {"unavailable": 3})
        for variant in report["counts"].values():
            for cell in variant.values():
                self.assertEqual(sum(cell.values()), 3)
            for method in ("quick_absent", "search_absent"):
                self.assertEqual(variant[method]["correct"], 0)
        whole_counts = report["counts"]["whole"]
        self.assertEqual(whole_counts["quick_present"]["correct"], 3)
        self.assertEqual(whole_counts["sequence"]["descriptive_correct"], 3)
        self.assertNotIn("oak", json.dumps(report).lower())
        for row in corpus["documents"]:
            self.assertEqual(
                report["inventory"][row["id"]]["sha256"],
                hashlib.sha256(row["text"].encode()).hexdigest(),
            )
        for trial in report["trials"]:
            donor = trial["author"]
            self.assertEqual(trial["sequence"]["version"], "writer-sequence-v1")
            self.assertNotEqual(trial["sequence"]["status"], "supported")
            self.assertEqual(
                [r["person_id"] for r in trial["sequence"]["rows"]],
                [donor, trial["rival"]],
            )
            for condition in ("present", "absent"):
                result = trial[condition]
                search = result["search"]
                self.assertIsNone(search["probability"])
                self.assertEqual(search["sample_source_ids"], [donor + "0"])
                candidates = {
                    r["person_id"] for r in search["ranked"] + search["excluded"]
                }
                self.assertEqual(donor in candidates, condition == "present")
                if condition == "absent":
                    self.assertFalse(
                        set(report["references"][donor])
                        & set(search["reference_source_ids"])
                    )
                if trial["variant"] == "short":
                    self.assertEqual(result["quick"]["status"], "insufficient")
                    self.assertEqual(search["comparison"]["status"], "unavailable")
            for pair in trial["pairs"].values():
                self.assertIsNone(pair["probability"])
                self.assertEqual(pair["left"]["documents"], [trial["sample"]])
                self.assertEqual(pair["adequate"], trial["variant"] != "short")

        short, base, copied, whole = report["trials"][:4]
        self.assertEqual(
            [r["sample"]["words"] for r in (short, base, copied, whole)],
            [18, 36, 44, 72],
        )
        self.assertEqual(whole["present"]["quick"]["leader_id"], "a")
        self.assertEqual(whole["sequence"]["status"], "descriptive")
        self.assertEqual(whole["pairs"]["same"]["right"]["documents"][0]["id"], "a1")
        self.assertEqual(copied["copy"]["source"], "b1")
        self.assertIn("shared_wording", copied["pairs"]["different"]["cautions"])
        for roster in ("present", "absent"):
            self.assertNotIn("b1", copied[roster]["search"]["reference_source_ids"])
            self.assertIn("b1", base[roster]["search"]["reference_source_ids"])

    def test_rejects_unverified_labels_and_question_reference_leakage(self):
        with self.assertRaisesMessage(ValueError, "independently confirmed"):
            evaluate(panel() | {"provenance": "attributed"})
        corpus = panel()
        del corpus["documents"][0]["author_reference"]
        with self.assertRaisesMessage(ValueError, "author_reference"):
            evaluate(corpus)
        for shared in ("conversation", "text"):
            corpus = panel()
            corpus["documents"][-1][shared] = corpus["documents"][0][shared]
            with self.assertRaisesMessage(ValueError, "context or copy"):
                evaluate(corpus)
