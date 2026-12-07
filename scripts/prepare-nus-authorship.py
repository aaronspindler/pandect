"""Write a local benchmark manifest from the NUS English SMS release of March 2015."""

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from itertools import islice
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

ARCHIVE_SHA256 = "bf73d77fce35c703dab21826cd2c1698205358c2c25b2d43da1f08671b825bdc"
MEMBER = "smsCorpus_en_2015.03.09_all.xml"
TOPICS = {
    "education": r"school|class(?:es)?|exams?|homework|lectures?|tutorials?|campus",
    "meals": r"breakfast|lunch|dinner|supper|meals?|restaurants?|canteen",
    "transport": r"bus(?:es)?|trains?|taxis?|cabs?|flights?|airport|stations?|mrt",
    "work": r"work|office|boss|clients?|shifts?|jobs?|colleagues?",
}
MARKERS = {
    topic: re.compile(rf"\b(?:{words})\b", re.I) for topic, words in TOPICS.items()
}
# Publisher replacements specified in Chen & Kan (2013), visible as literal tokens.
PLACEHOLDER = re.compile(r"<(?:#|DECIMAL|EMAIL|TIME|DATE|URL|IP)>", re.I)
FORWARDED = re.compile(r"^\s*(?:fw|fwd|forwarded)\s*:", re.I)


def declared_topic(text):
    hits = {topic: list(pattern.finditer(text)) for topic, pattern in MARKERS.items()}
    topics = [topic for topic, matches in hits.items() if matches]
    if len(topics) != 1:
        return None, []
    topic = topics[0]
    exclusions = [
        {"start": m.start(), "end": m.end(), "reason": reason}
        for matches, reason in (
            (hits[topic], "Keyword used to assign benchmark topic proxy"),
            (PLACEHOLDER.finditer(text), "NUS corpus anonymization placeholder"),
        )
        for m in matches
    ]
    return topic, sorted(exclusions, key=lambda span: span["start"])


def select(rows, cap=60):
    # Round-robin by topic, then by recipient, so a single busy dyad cannot take
    # all positions when other recipients exist. Never consult comparison scores.
    by_writer = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for row in rows:
        by_writer[row["author"]][row["topic"]][row["recipient"]].append(row)
    selected = []
    for writer in sorted(by_writer):
        topics = []
        for _, recipients in sorted(by_writer[writer].items()):
            queues = []
            for _, messages in sorted(recipients.items()):
                messages.sort(
                    key=lambda row: hashlib.sha256(row["id"].encode()).digest()
                )
                queues.append(messages)
            topics.append(interleave(queues))
        selected.extend(islice(interleave(topics), cap))
    return selected


def interleave(sequences):
    active = list(map(iter, sequences))
    while active:
        remaining = []
        for iterator in active:
            row = next(iterator, None)
            if row is not None:
                yield row
                remaining.append(iterator)
        active = remaining


def prepare(xml):
    donors, phones = defaultdict(set), defaultdict(set)
    counts = Counter()
    rows = []
    for _, msg in ElementTree.iterparse(xml, events=("end",)):
        if msg.tag != "message":
            continue
        profile = msg.find("messageProfile")
        method = msg.find("collectionMethod").get("method")
        if (
            method in {"SMS Export", "SMS Upload"}
            and profile.get("type") == "send"
            and profile.get("language") == "en"
        ):
            donor = msg.findtext("source/userProfile/userID")
            phone = msg.findtext("source/srcNumber")
            recipient = msg.findtext("destination/destNumber")
            text = msg.findtext("text") or ""
            if all(v and v.lower() != "unknown" for v in (donor, phone, recipient)):
                donors[donor].add(phone)
                phones[phone].add(donor)
                topic, exclusions = declared_topic(text)
                key = " ".join(text.casefold().split())
                counts[key] += 1
                if topic and not FORWARDED.search(text) and len(text) <= 6000:
                    # Direction-independent dyad keeps reciprocal SMS together.
                    conversation = json.dumps(
                        sorted((phone, recipient)), separators=(",", ":")
                    )
                    rows.append(
                        (
                            key,
                            phone,
                            {
                                "id": "nus:" + msg.attrib["id"],
                                "author": donor,
                                "conversation": conversation,
                                "recipient": recipient,
                                "topic": topic,
                                "genre": "SMS",
                                "text": text,
                                "exclusions": exclusions,
                            },
                        )
                    )
        msg.clear()
    eligible = (
        row
        for key, phone, row in rows
        if counts[key] == 1 and len(donors[row["author"]]) == len(phones[phone]) == 1
    )
    return {
        "version": "NUS-English-SMS-2015.03.09-device-topic-v1",
        "population": (
            "NUS English SMS donors with sent-box export or upload and an "
            "unambiguous benchmark topic keyword"
        ),
        "language": "English",
        "provenance": "attributed",
        "archive_sha256": ARCHIVE_SHA256,
        "documents": select(eligible),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    with args.archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != ARCHIVE_SHA256:
            parser.error("Expected the documented March 2015 NUS English XML ZIP.")
    with ZipFile(args.archive) as archive, archive.open(MEMBER) as xml:
        print(json.dumps(prepare(xml), ensure_ascii=False))


if __name__ == "__main__":
    main()
