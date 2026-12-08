"""Prepare a fresh, participant-labeled conversation cohort from PhotoBook logs."""

import argparse
import hashlib
import json
import os
from collections import Counter, defaultdict
from pathlib import Path
from zipfile import ZipFile

ARCHIVE_SHA256 = "d90d0dc9148e3487e172f1217050ab7a1bcef2dfaa306cc3856281ea59b34335"
WRITERS = 60
GAMES = 3
MESSAGES = 8


def order(identifier):
    return hashlib.sha256(f"photobook-ranking-v1:{identifier}".encode()).digest()


def _games(archive):
    from text.analysis.shared import WORD, spread_indices

    games = defaultdict(list)
    occurrences = Counter()
    for path in sorted(archive.namelist()):
        if not path.startswith("logs/") or not path.endswith(".json"):
            continue
        game = json.loads(archive.read(path))
        game_id = game["game_id"]
        # One side per game avoids putting two candidate writers' messages
        # from the same conversation into the benchmark.
        side = order(game_id)[0] % 2
        participants = dict(zip(game["agent_labels"], game["agent_ids"], strict=True))
        author, recipient = (game["agent_ids"][i] for i in (side, 1 - side))
        messages = []
        for round_data in game["rounds"]:
            for i, msg in enumerate(round_data["messages"]):
                text = msg["message"]
                if text.startswith("<") or not text.strip() or len(text) > 6000:
                    continue
                if participants[msg["speaker"]] != msg["agent_id"]:
                    raise ValueError(
                        "The game and message participant labels disagree."
                    )
                if msg["agent_id"] == author:
                    key = tuple(
                        word.casefold().replace("’", "'") for word in WORD.findall(text)
                    )
                    if key:
                        occurrences[key] += 1
                        messages.append((round_data["round_nr"], i, key, text))
        games[author].append((game_id, game["domain_id"], recipient, messages))

    eligible = defaultdict(list)
    for author in sorted(games, key=order):
        for game_id, topic, recipient, messages in sorted(
            games[author], key=lambda g: order(g[0])
        ):
            messages = [m for m in messages if occurrences[m[2]] == 1]
            if len(messages) < MESSAGES:
                continue
            documents = []
            for index in spread_indices(len(messages), MESSAGES):
                round_no, turn, _, text = messages[index]
                documents.append(
                    {
                        "id": f"pb:{game_id:04d}:{round_no:02d}:{turn:04d}",
                        "author": str(author),
                        "recipient": str(recipient),
                        "conversation": f"game:{game_id:04d}",
                        "topic": f"image-domain:{topic}",
                        "genre": "study chat",
                        "text": text,
                    }
                )
            eligible[str(author)].append(documents)
    return eligible


def _select(games, count, blocked_people=(), blocked_games=()):
    chosen = []
    for author, candidates in games.items():
        if author in blocked_people:
            continue
        topics = set()
        partners = set()
        documents = []
        for group in candidates:
            first = group[0]
            topic, recipient = first["topic"], first["recipient"]
            if (
                topic in topics
                or recipient in partners
                or recipient in blocked_people
                or first["conversation"] in blocked_games
            ):
                continue
            documents.extend(group)
            topics.add(topic)
            partners.add(recipient)
            if len(topics) == GAMES:
                chosen.extend(documents)
                break
        if len(chosen) == count * GAMES * MESSAGES:
            break
    return chosen


def _manifest(documents, version):
    return {
        "version": version,
        "population": (
            "Repeat PhotoBook participants across distinct partners and image domains"
        ),
        "language": "English",
        "provenance": "attributed",
        "archive_sha256": ARCHIVE_SHA256,
        "documents": documents,
    }


def prepare(archive):
    return _manifest(
        _select(_games(archive), WRITERS), "PhotoBook-game-logs-writer-search-v1"
    )


def _linked_games(prior, fresh):
    """Return proposed games with a copy link to another game in either set."""
    from text.analysis.pair_linguistics import copy_groups, prepare_document

    rows = prior + fresh
    copies = copy_groups([prepare_document(r["id"], r["text"]) for r in rows])
    sources = defaultdict(set)
    for group, row in zip(copies, rows, strict=True):
        sources[group].add(row["conversation"])
    return {
        row["conversation"]
        for group, row in zip(copies[len(prior) :], fresh, strict=True)
        if len(sources[group]) > 1
    }


def confirmation(archive):
    """Enroll five disjoint complete rosters in the original deterministic order."""
    games = _games(archive)
    prior = _select(games, WRITERS)
    blocked_people = {r[k] for r in prior for k in ("author", "recipient")}
    blocked_games = {r["conversation"] for r in prior}
    for number in range(1, 6):
        while True:
            fresh = _select(games, 12, blocked_people, blocked_games)
            if len(fresh) < 12 * GAMES * MESSAGES:
                return
            linked = _linked_games(prior, fresh)
            if not linked:
                break
            blocked_games.update(linked)
        yield _manifest(
            fresh, f"PhotoBook-writer-search-confirmation-v1-roster-{number}"
        )
        prior.extend(fresh)
        blocked_people.update(r[k] for r in fresh for k in ("author", "recipient"))
        blocked_games.update(r["conversation"] for r in fresh)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", type=Path)
    parser.add_argument(
        "--confirmation-dir",
        type=Path,
        help="Write up to five independent 12-writer confirmation manifests here.",
    )
    args = parser.parse_args()
    with args.logs.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != ARCHIVE_SHA256:
            parser.error("Supply the documented PhotoBook game logs ZIP.")
        with ZipFile(source) as archive:
            if args.confirmation_dir is None:
                print(json.dumps(prepare(archive), ensure_ascii=False))
                return
            import django

            os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
            django.setup()
            args.confirmation_dir.mkdir(parents=True, exist_ok=True)
            for i, roster in enumerate(confirmation(archive), 1):
                path = args.confirmation_dir / f"photobook-confirmation-{i}.json"
                path.write_text(
                    json.dumps(roster, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                print(path)


if __name__ == "__main__":
    main()
