import io
import json
from unittest.mock import patch
from zipfile import ZipFile

from django.test import SimpleTestCase

from scripts import prepare_photobook_ranking as photobook


class PhotoBookRankingTests(SimpleTestCase):
    def game(self, game_id, domain, partner):
        side = photobook.order(game_id)[0] % 2
        writer, other = ("A", "B") if side == 0 else ("B", "A")
        people = {writer: 11, other: partner}
        texts = [
            (writer, "<selection> button"),
            (writer, "Repeated wording"),
            (other, "Partner's words"),
            (writer, f"  My {chr(97 + game_id)} passage! 😀  "),
        ]
        return {
            "game_id": game_id,
            "domain_id": domain,
            "agent_labels": ["A", "B"],
            "agent_ids": [people["A"], people["B"]],
            "rounds": [
                {
                    "round_nr": 0,
                    "messages": [
                        {"speaker": label, "agent_id": people[label], "message": text}
                        for label, text in texts
                    ],
                }
            ],
        }

    def prepare(self, games):
        with ZipFile(io.BytesIO(), "w") as archive:
            for g in games:
                archive.writestr(f"logs/{g['game_id']}.json", json.dumps(g))
            with (
                patch.object(photobook, "MESSAGES", 1),
                patch.object(photobook, "GAMES", 2),
            ):
                return photobook.prepare(archive)

    def test_original_text_and_participant_labels_across_distinct_games(self):
        games = [self.game(0, 0, 12), self.game(1, 1, 13)]
        result = self.prepare(games)
        self.assertEqual(result["provenance"], "attributed")
        self.assertEqual(
            {d["text"] for d in result["documents"]},
            {"  My a passage! 😀  ", "  My b passage! 😀  "},
        )
        self.assertEqual({r["author"] for r in result["documents"]}, {"11"})
        self.assertEqual({r["recipient"] for r in result["documents"]}, {"12", "13"})
        self.assertEqual(self.prepare(games[::-1]), result)
        self.assertEqual(self.prepare([games[0], self.game(1, 1, 12)])["documents"], [])
        self.assertEqual(self.prepare([games[0], self.game(1, 0, 13)])["documents"], [])

    def test_disagreed_game_and_message_labels_fail(self):
        game = self.game(0, 0, 12)
        game["rounds"][0]["messages"][1]["agent_id"] = 99
        with self.assertRaisesMessage(ValueError, "participant labels disagree"):
            self.prepare([game])
