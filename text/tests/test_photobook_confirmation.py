from string import ascii_lowercase
from unittest.mock import patch

from django.test import SimpleTestCase

from scripts import prepare_photobook_ranking as photobook


def message(author, partner, game, text):
    return {
        "author": author,
        "recipient": partner,
        "conversation": game,
        "topic": game,
        "id": f"{game}-{author}",
        "text": text,
    }


class PhotoBookConfirmationTests(SimpleTestCase):
    def test_enrolls_complete_disjoint_rosters_and_replaces_linked_games(self):
        shared = "eight successive words stay together in this excerpt"
        games = {
            "prior": [[message("prior", "prior-partner", "prior-game", shared)]],
            "prior-partner": [[message("prior-partner", "unused", "other", "Hello")]],
        }
        for letter in ascii_lowercase:
            author, partner = f"writer-{letter}", f"partner-{letter}"
            games[author] = [[message(author, partner, letter, f"Writing {letter}!")]]
        games["writer-a"][:0] = [
            [message("writer-a", "prior", "old-partner", "Forbidden")],
            [message("writer-a", "other", "prior-game", "Prior conversation")],
            [message("writer-a", "another", "copy", f"A prefix before {shared}.")],
        ]
        games["writer-m"].insert(
            0, [message("writer-m", "partner-a", "earlier-partner", "Earlier partner")]
        )
        with (
            patch.object(photobook, "_games", return_value=games),
            patch.object(photobook, "WRITERS", 1),
            patch.object(photobook, "GAMES", 1),
            patch.object(photobook, "MESSAGES", 1),
        ):
            first, second = list(photobook.confirmation(None))
        for roster, expected in [
            (first, ascii_lowercase[:12]),
            (second, ascii_lowercase[12:24]),
        ]:
            self.assertEqual(
                [r["conversation"] for r in roster["documents"]], list(expected)
            )

    def test_copy_links_propagate_across_proposed_games(self):
        first = "one two three four five six seven eight"
        second = "sing me a song from the old country"
        rows = [
            message("a", "p", "a-game", first),
            message("b", "q", "b-game", f"{first} and {second}"),
            message("c", "r", "c-game", f"Please {second}"),
            message("d", "s", "d-game", "A separate game."),
        ]
        self.assertEqual(
            photobook._linked_games(rows[:1], rows[1:]), {"b-game", "c-game"}
        )
