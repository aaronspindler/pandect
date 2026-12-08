import json
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

from django.test import SimpleTestCase

from scripts import prepare_persuasion_writer_transfer as study


class PersuasionTransferTests(SimpleTestCase):
    def test_selects_chronological_intact_turns_in_the_recorded_role(self):
        def utterance(i, text, author="writer", role=1):
            return {
                "id": str(i),
                "root": "0",
                "user": author,
                "meta": {"role": role},
                "text": text,
            }

        turns = [
            utterance(8, "First in order. 😀"),
            utterance(12, "  Second, clearly!  "),
            utterance(2, "OK."),
            utterance(3, "ok!"),
            utterance(1, "Request by partner", "partner", 0),
        ]
        speakers = {"0": {"user_ee": "writer", "user_er": "partner"}}
        with ZipFile(BytesIO(), "w") as archive, patch.object(study, "TURNS", 2):
            archive.writestr(study.PREFIX + "conversations.json", json.dumps(speakers))
            archive.writestr(
                study.PREFIX + "utterances.jsonl",
                "\n".join(json.dumps(t) for t in reversed(turns)),
            )
            (dialogue,) = study._dialogues(archive)["writer"]
        self.assertEqual(
            [row["text"] for row in dialogue], [turns[0]["text"], turns[1]["text"]]
        )
        self.assertEqual(
            [row["id"] for row in dialogue], ["p4g:turn:00008", "p4g:turn:00012"]
        )
        self.assertTrue(all(row["recipient"] == "partner" for row in dialogue))

        turns[0]["user"] = "mismatched-writer"
        with ZipFile(BytesIO(), "w") as archive:
            archive.writestr(study.PREFIX + "conversations.json", json.dumps(speakers))
            archive.writestr(study.PREFIX + "utterances.jsonl", json.dumps(turns[0]))
            with self.assertRaisesMessage(ValueError, "speaker labels disagree"):
                study._dialogues(archive)

    def test_requires_disjoint_people_whole_dialogues_and_independent_text(self):
        def turn(who, recipient, source, text):
            return {
                "author": who,
                "recipient": recipient,
                "conversation": source,
                "id": source,
                "text": text,
            }

        prior = [
            turn(
                "old writer", "old partner", "original", "This whole passage is copied!"
            )
        ]
        writers = {
            "a": [
                [turn("a", "p1", "copy", "This whole passage is copied!")],
                [turn("a", "p1", "first", "Earth.")],
                [turn("a", "p1", "same partner", "Sky.")],
                [turn("a", "p2", "second", "River.")],
            ],
            "b": [
                [turn("b", "p1", "used partner", "Dusk.")],
                [turn("b", "p3", "third", "Evening.")],
                [turn("b", "p4", "fourth", "Morning.")],
            ],
            "c": [[turn("c", "old writer", "overlap", "Dawn.")]],
        }
        with (
            patch.object(study, "_dialogues", return_value=writers),
            patch.object(study, "order", side_effect=lambda x: x),
            patch.object(study, "WRITERS", 1),
            patch.object(study, "PARTNERS", 2),
            patch.object(study, "TURNS", 1),
        ):
            first, second = study.prepare(None, prior)
        self.assertEqual([r["id"] for r in first["documents"]], ["first", "second"])
        self.assertEqual([r["id"] for r in second["documents"]], ["third", "fourth"])
