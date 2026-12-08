"""Prepare fixed, same-role Persuasion for Good rosters for writer-model transfer."""

import argparse
import hashlib
import json
import os
from collections import Counter, defaultdict
from pathlib import Path
from zipfile import ZipFile

from scripts.prepare_photobook_ranking import _linked_games
from text.analysis.shared import WORD, spread_indices

ARCHIVE_SHA256 = "8d400dcb57e3c45ee7553742562679614abbc197536e9ed57ff77def6e176621"
PREFIX = "persuasionforgood-corpus/"
WRITERS = 12
PARTNERS = 3
TURNS = 8


def order(identifier):
    return hashlib.sha256(f"p4g-writer-transfer-v1:{identifier}".encode()).digest()


def _dialogues(archive):
    with archive.open(PREFIX + "conversations.json") as stream:
        speakers = json.load(stream)
    turns = defaultdict(list)
    occurrences = Counter()
    with archive.open(PREFIX + "utterances.jsonl") as stream:
        for line in stream:
            row = json.loads(line)
            if row["meta"]["role"] != 1:
                continue
            root, author = row["root"], row["user"]
            if author != speakers[root]["user_ee"]:
                raise ValueError("Conversation and persuadee speaker labels disagree.")
            text = row["text"]
            if not text.strip() or len(text) > 6000:
                continue
            words = tuple(w.casefold().replace("’", "'") for w in WORD.findall(text))
            if words:
                turns[root].append((int(row["id"]), text, words))
                occurrences[words] += 1
    writers = defaultdict(list)
    for root in sorted(turns, key=order):
        unique = sorted(t for t in turns[root] if occurrences[t[2]] == 1)
        if len(unique) < TURNS:
            continue
        author, partner = speakers[root]["user_ee"], speakers[root]["user_er"]
        dialogue = []
        for i in spread_indices(len(unique), TURNS):
            utterance_id, text, _ = unique[i]
            dialogue.append(
                {
                    "id": f"p4g:turn:{utterance_id:05d}",
                    "text": text,
                    "author": author,
                    "recipient": partner,
                    "conversation": f"p4g:dialogue:{root}",
                    "genre": "study chat",
                    "topic": "charitable donation",
                }
            )
        writers[author].append(dialogue)
    return writers


def _select(writers, blocked_people, blocked_dialogues):
    roster = []
    for author in sorted(writers, key=order):
        if author in blocked_people:
            continue
        partners = set()
        picked = []
        for dialogue in writers[author]:
            first = dialogue[0]
            partner = first["recipient"]
            if (
                first["conversation"] in blocked_dialogues
                or partner in partners
                or partner in blocked_people
            ):
                continue
            picked.extend(dialogue)
            partners.add(partner)
            if len(partners) == PARTNERS:
                roster.extend(picked)
                break
        if len(roster) == WRITERS * PARTNERS * TURNS:
            return roster
    return []


def prepare(archive, source_documents):
    writers = _dialogues(archive)
    prior = list(source_documents)
    blocked_people = {r[key] for r in prior for key in ("author", "recipient")}
    blocked_dialogues = {r["conversation"] for r in prior}
    for number in range(1, 4):
        while True:
            roster = _select(writers, blocked_people, blocked_dialogues)
            if not roster:
                return
            linked = _linked_games(prior, roster)
            if not linked:
                break
            blocked_dialogues.update(linked)
        yield {
            "version": f"PersuasionForGood-persuadee-writer-transfer-v1-{number}",
            "population": (
                "Repeat persuadees with eight intact turns and three partners"
            ),
            "language": "English",
            "provenance": "attributed",
            "archive_sha256": ARCHIVE_SHA256,
            "documents": roster,
        }
        prior.extend(roster)
        blocked_people.update(r[key] for r in roster for key in ("author", "recipient"))
        blocked_dialogues.update(r["conversation"] for r in roster)


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--source", required=True, help="Original PhotoBook manifest.")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
    django.setup()
    from scripts.evaluate_frozen_writer_transfer import frozen_model
    from scripts.evaluate_writer_recovery import _digest
    from text.analysis.pair_training import load_json

    source = load_json(args.source, 32 * 1024 * 1024)
    if _digest(source) != frozen_model()["source_sha256"]:
        parser.error("Supply the original PhotoBook source for the copy audit.")
    with args.archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != ARCHIVE_SHA256:
            parser.error("Supply the documented ConvoKit Persuasion for Good v1 ZIP.")
        with ZipFile(stream) as archive:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            for i, roster in enumerate(prepare(archive, source["documents"]), 1):
                path = args.output_dir / f"persuasion-transfer-{i}.json"
                path.write_text(
                    json.dumps(roster, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                print(path)


if __name__ == "__main__":
    main()
