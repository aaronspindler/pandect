import importlib.util
import io
from pathlib import Path
from unittest import TestCase
from xml.etree import ElementTree


def script(name):
    path = Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nus = script("prepare-nus-authorship")
review = script("review-pair-corpus")


def message(
    archive, identifier, text, donor, phone, recipient, method="SMS Export", kind="send"
):
    doc = ElementTree.SubElement(archive, "message", id=identifier)
    ElementTree.SubElement(doc, "text").text = text
    source = ElementTree.SubElement(doc, "source")
    ElementTree.SubElement(source, "srcNumber").text = phone
    user = ElementTree.SubElement(source, "userProfile")
    ElementTree.SubElement(user, "userID").text = donor
    destination = ElementTree.SubElement(doc, "destination")
    ElementTree.SubElement(destination, "destNumber").text = recipient
    ElementTree.SubElement(doc, "collectionMethod", method=method)
    ElementTree.SubElement(doc, "messageProfile", type=kind, language="en")


class ShortMessageBenchmarkTests(TestCase):
    def test_source_filters_topic_proxy_and_anonymization_offsets(self):
        archive = ElementTree.Element("sms")
        message(archive, "1", "Café for LUNCH at <TIME>?", "A", "a", "b")
        message(archive, "2", "My train is here.", "B", "b", "a")
        message(archive, "3", "My train after lunch.", "A", "a", "c")
        message(archive, "4", "This message has no keywords.", "A", "a", "c")
        message(archive, "5", "My train is late.", "A", "a", "c", kind="received")
        message(
            archive,
            "6",
            "Lunch was fun!",
            "A",
            "a",
            "c",
            method="Web-based Transcription",
        )
        message(archive, "7", "Meet after school.", "A", "a", "c")
        message(archive, "8", "Meet after SCHOOL.", "B", "b", "d")
        message(archive, "9", "Fw: Meet my boss!", "B", "b", "d")
        message(archive, "10", "At school now.", "C", "c", "d")
        message(archive, "11", "See you.", "C", "another-phone", "d")
        result = nus.prepare(io.BytesIO(ElementTree.tostring(archive)))
        self.assertEqual(result["provenance"], "attributed")
        a, b = result["documents"]
        self.assertEqual([a["id"], b["id"]], ["nus:1", "nus:2"])
        self.assertEqual(a["conversation"], b["conversation"])
        self.assertEqual(a["topic"], "meals")
        self.assertEqual(a["text"], "Café for LUNCH at <TIME>?")
        self.assertEqual(
            [a["text"][s["start"] : s["end"]] for s in a["exclusions"]],
            ["LUNCH", "<TIME>"],
        )
        self.assertNotIn("event", a)

    def test_cap_rotates_topics_and_recipients(self):
        rows = [
            dict(
                id=f"{topic}-{recipient}-{i}",
                topic=topic,
                recipient=recipient,
                author="A",
            )
            for topic in ["one", "two"]
            for recipient in ["a", "b"]
            for i in range(5)
        ]
        sample = nus.select(rows, cap=4)
        self.assertEqual(sample, nus.select(reversed(rows), cap=4))
        self.assertEqual(len({(r["topic"], r["recipient"]) for r in sample}), 4)


class BlindIntakeTests(TestCase):
    def setUp(self):
        self.corpus = dict(
            version="fixture",
            population="fixture",
            language="English",
            provenance="synthetic",
            documents=[
                dict(id="1", text="Original.", author="purported", prediction=0.9)
            ],
        )
        self.review = review.worksheet(review.sources(self.corpus))
        self.row = self.review["documents"][0]

    def test_worksheet_hides_labels_predictions_and_writing(self):
        self.assertNotIn("text", self.row)
        self.assertNotIn("prediction", self.row)
        self.assertEqual(self.row["author"], "")

    def test_assemble_keeps_originals_and_declared_synthetic_status(self):
        self.review["reviewer"] = "local-reviewer"
        self.corpus["message_genres"] = ["study chat"]
        self.row.update(
            decision="confirmed",
            author="reviewed",
            author_reference="record A",
            conversation="thread A",
            topic="study",
            genre="SMS",
        )
        result = review.assemble(self.corpus, self.review)
        (doc,) = result["documents"]
        self.assertEqual(doc["text"], "Original.")
        self.assertEqual(doc["author"], "reviewed")
        self.assertEqual(result["provenance"], "synthetic")
        self.assertEqual(result["message_genres"], ["study chat"])
        self.assertEqual(doc["author_reference"], "record A")
        self.row["event"] = "event A"
        with self.assertRaisesRegex(ValueError, "event"):
            review.assemble(self.corpus, self.review)
        self.row["event_reference"] = "record B"
        self.corpus["documents"][0]["text"] += " changed"
        with self.assertRaisesRegex(ValueError, "changed"):
            review.assemble(self.corpus, self.review)

    def test_missing_stale_or_duplicate_decisions_fail(self):
        self.review["reviewer"] = "local-reviewer"
        with self.assertRaisesRegex(ValueError, "confirmed or exclude"):
            review.assemble(self.corpus, self.review)
        self.row["decision"] = "exclude"
        self.review["documents"].append(dict(self.row))
        with self.assertRaisesRegex(ValueError, "repeated"):
            review.assemble(self.corpus, self.review)
        self.review["documents"] = []
        with self.assertRaisesRegex(ValueError, "every original"):
            review.assemble(self.corpus, self.review)
