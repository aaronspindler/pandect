"""Prepare an attributed single-topic stress test from Persuasion for Good v1."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

ARCHIVE_SHA256 = "8d400dcb57e3c45ee7553742562679614abbc197536e9ed57ff77def6e176621"
PREFIX = "persuasionforgood-corpus/"


def prepare(archive):
    with archive.open(PREFIX + "conversations.json") as stream:
        conversations = json.load(stream)
    longest = {}
    with archive.open(PREFIX + "utterances.jsonl") as stream:
        for line in stream:
            row = json.loads(line)
            if row["meta"]["role"] != 1:
                continue
            root = row["root"]
            author = row["user"]
            if author != conversations[root]["user_ee"]:
                raise ValueError(
                    "Conversation and utterance participant labels disagree."
                )
            text = row["text"]
            if not text.strip() or len(text) > 6000:
                continue
            # One intact persuadee turn per conversation, selected before
            # scoring. A longer turn has more opportunity to meet writing minima.
            key = (len(text), row["id"])
            if root not in longest or key > longest[root][0]:
                longest[root] = (
                    key,
                    {
                        "id": "p4g:" + row["id"],
                        "author": author,
                        "recipient": conversations[root]["user_er"],
                        "conversation": root,
                        "genre": "study chat",
                        "topic": "charitable donation",
                        "text": text,
                    },
                )
    counts = Counter(row["author"] for _, row in longest.values())
    return {
        "version": "PersuasionForGood-ConvoKit-v1-persuadee-longest-v1",
        "population": "Repeat persuadees in a single charitable donation chat study",
        "language": "English",
        "provenance": "attributed",
        "archive_sha256": ARCHIVE_SHA256,
        "documents": sorted(
            (row for _, row in longest.values() if counts[row["author"]] >= 2),
            key=lambda row: row["id"],
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    with args.archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != ARCHIVE_SHA256:
            parser.error("Supply the documented ConvoKit Persuasion for Good v1 ZIP.")
    with ZipFile(args.archive) as archive:
        print(json.dumps(prepare(archive), ensure_ascii=False))
