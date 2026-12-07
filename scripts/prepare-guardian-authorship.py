"""Emit the reproducible local benchmark manifest from the original Guardian ZIP."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

ARCHIVE_SHA256 = "8bb1130a697ee5943bcb6e24989aa477341a8ce1b9e057955cf010b27e8a9d06"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    with args.archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != ARCHIVE_SHA256:
            parser.error("Expected the documented Guardian archive and checksum.")
    documents = []
    count = Counter()
    with ZipFile(args.archive) as corpus:
        for name in sorted(corpus.namelist()):
            path = PurePosixPath(name)
            if (
                len(path.parts) != 5
                or path.parts[:2] != ("Guardian", "Guardian_original")
                or path.suffix != ".txt"
            ):
                continue
            topic, author = path.parts[2:4]
            if count[author, topic] >= 2:
                continue
            try:
                text = corpus.read(name).decode("cp1252")
            except UnicodeDecodeError:
                continue
            if not 1 <= len(text) <= 6000:
                continue
            count[author, topic] += 1
            documents.append(
                dict(
                    id=name,
                    author=author,
                    conversation=name,
                    topic=topic,
                    genre="book review" if topic == "Books" else "opinion column",
                    text=text,
                )
            )
    print(
        json.dumps(
            {
                "version": "Guardian_original-2-per-section-v1",
                "population": (
                    "Bylined Guardian newspaper contributors in the Stamatatos corpus"
                ),
                "language": "English",
                "provenance": "verified",
                "documents": documents,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
