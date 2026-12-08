"""Prepare held-out English Wikipedia reply rosters for frozen writer verification."""

import argparse
import hashlib
import ipaddress
import json
import os
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from zipfile import ZipFile

from scripts.prepare_photobook_ranking import _linked_games
from text.analysis.shared import spread_indices

ARCHIVE_SHA256 = "84e2d1ac60a3269251b5e175e549fc65cec875fdc926f99172b5b70d3ca1b122"
DIRECTORY = "conversations-gone-awry-corpus/"
GENRE = "Wikipedia talk reply"
# Omit an entire rendered comment when a known marker could supply quoted,
# signed or platform-generated wording. Keep the text of accepted comments intact.
MARKUP = re.compile(
    r"https?://|www\.|\[\[|\{\{|<[/!?a-z][^>]*>|\[[a-z_]+\s*:"
    r"|\b(?:utc|gmt)\b|~{3,}|\((?:user\s+)?talk\)|\bunsigned\b"
    r"|(?:^|\n)\s*(?:>|:)|(?:^|\s)user(?:[ _]talk)?:|\[/?quote\]"
    r"|(?:^|\s)[–—-]{1,2}\s*\S[^.!?\n]{0,45}\s*$|[▪◦★☆✉☎]{2,}\s*$",
    re.IGNORECASE,
)


def order(label):
    return hashlib.sha256(f"cga-wiki-transfer-v1:{label}".encode()).hexdigest()


@lru_cache(maxsize=16384)
def account(label):
    if not label or label.casefold() in {
        "unknown",
        "anonymous",
        "anon",
        "deleted",
        "[deleted]",
        "[removed]",
    }:
        return False
    if re.search(r"bot(?:\d+)?$|^user[ _#]*\d+$", label, re.IGNORECASE):
        return False
    try:
        ipaddress.ip_address(label)
    except ValueError:
        return True
    return False


def exchange_groups(archive):
    from text.analysis.pair_methods import MAX_DOCUMENT_CHARS

    pages = json.loads(archive.read(DIRECTORY + "conversations.json"))
    comments = {}
    with archive.open(DIRECTORY + "utterances.jsonl") as lines:
        for line in lines:
            row = json.loads(line)
            # The parsed NLP tree dominates the file size and is never scored.
            row["header"] = row.pop("meta")["is_section_header"]
            comments[row["id"]] = row
    groups = defaultdict(lambda: defaultdict(list))
    for row in comments.values():
        thread = row["conversation_id"]
        parent = comments.get(row["reply-to"])
        if (
            row["header"]
            or not parent
            or parent["header"]
            or parent["conversation_id"] != thread
        ):
            continue
        author, partner = row["speaker"], parent["speaker"]
        if author == partner or not account(author) or not account(partner):
            continue
        body = row["text"]
        if not body.strip() or len(body) > MAX_DOCUMENT_CHARS or MARKUP.search(body):
            continue
        # Editor accounts can appear explicitly in mentions and custom signatures.
        folded = body.replace("_", " ").casefold()
        if any(s.replace("_", " ").casefold() in folded for s in (author, partner)):
            continue
        page = pages[thread]["page_id"]
        groups[author][page, thread, partner].append(
            (row["timestamp"], row["id"], parent["id"], body)
        )
    return groups


def _cohort(groups, blocked_people, blocked_threads):
    docs = []
    writers = 0
    people = set(blocked_people)
    threads = set(blocked_threads)
    for author in sorted(groups, key=order):
        if author in people:
            continue
        sides = groups[author]
        ordered = sorted(
            sides, key=lambda k: (-len(sides[k]), order(k[1]), order(k[2]))
        )
        chosen = []
        pages = set()
        partners = set()
        for page, thread, partner in ordered:
            if (
                thread in threads
                or page in pages
                or partner in people
                or partner in partners
            ):
                continue
            chosen.append((page, thread, partner))
            pages.add(page)
            partners.add(partner)
            if len(chosen) == 3:
                break
        if len(chosen) != 3:
            continue
        for page, thread, partner in chosen:
            messages = sorted(sides[page, thread, partner])
            for i in spread_indices(len(messages), min(8, len(messages))):
                timestamp, identifier, parent_id, text = messages[i]
                docs.append(
                    {
                        "id": f"cga-wiki:{int(timestamp):010d}:{identifier}",
                        "source_utterance_id": identifier,
                        "reply_to": parent_id,
                        "author": "wiki-account:" + order(author),
                        "recipient": "wiki-account:" + order(partner),
                        "conversation": "wiki-thread:" + thread,
                        "topic": f"wiki-page:{page}",
                        "genre": GENRE,
                        "text": text,
                    }
                )
            threads.add(thread)
        people.update((author, *partners))
        writers += 1
        if writers == 12:
            return docs, people, threads
    return [], people, threads


def rosters(archive, original):
    groups = exchange_groups(archive)
    people = set()
    threads = set()
    prior = list(original)
    for number in range(1, 6):
        while True:
            docs, next_people, next_threads = _cohort(groups, people, threads)
            if not docs:
                return
            linked = _linked_games(prior, docs)
            if not linked:
                break
            threads.update(s.removeprefix("wiki-thread:") for s in linked)
        yield {
            "version": f"CGA-WIKI-transfer-v1-roster-{number}",
            "population": (
                "English Wikipedia editors across distinct pages and partners"
            ),
            "language": "English",
            "provenance": "attributed",
            "archive_sha256": ARCHIVE_SHA256,
            "documents": docs,
        }
        prior.extend(docs)
        people, threads = next_people, next_threads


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
            parser.error("Supply the documented Cornell CGA-WIKI archive.")
        with ZipFile(stream) as archive:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            for i, result in enumerate(rosters(archive, source["documents"]), 1):
                path = args.output_dir / f"cga-wiki-{i}.json"
                path.write_text(
                    json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                print(path)


if __name__ == "__main__":
    main()
