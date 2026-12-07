"""Prepare blind label worksheets and assemble independently reviewed local corpora."""

import argparse
import hashlib
import json
from pathlib import Path

REQUIRED = ("author", "author_reference", "conversation", "topic", "genre")
OPTIONAL = ("recipient", "event", "event_reference")


def read(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Input exceeds 8 MiB.")
    return json.loads(raw)


def label(record, key):
    value = record.get(key)
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 256:
        raise ValueError(f"Supply a nonempty {key} of up to 256 characters.")
    return value.strip()


def sources(manifest):
    if not isinstance(manifest, dict):
        raise ValueError("Supply a source manifest.")
    documents = manifest.get("documents")
    if not isinstance(documents, list) or not 1 <= len(documents) <= 4000:
        raise ValueError("Supply between 1 and 4,000 original documents.")
    originals = {}
    for doc in documents:
        if not isinstance(doc, dict):
            raise ValueError("Supply a document object.")
        key = label(doc, "id")
        if key in originals or not isinstance(doc.get("text"), str):
            raise ValueError("Supply unique document IDs with their original text.")
        originals[key] = {k: doc[k] for k in ("id", "text", "exclusions") if k in doc}
    return originals


def digest(original):
    canonical = json.dumps(
        original, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def worksheet(originals):
    return {
        "reviewer": "",
        "documents": [
            {
                "id": key,
                "source_sha256": digest(doc),
                "decision": "",
                **dict.fromkeys((*REQUIRED, *OPTIONAL), ""),
            }
            for key, doc in sorted(originals.items())
        ],
    }


def assemble(manifest, review):
    originals = sources(manifest)
    if not isinstance(review, dict) or not isinstance(review.get("documents"), list):
        raise ValueError("Supply the completed review worksheet.")
    reviewer = label(review, "reviewer")
    confirmed, excluded = [], []
    seen = set()
    for row in review["documents"]:
        if not isinstance(row, dict):
            raise ValueError("Supply a review decision for each document.")
        key = label(row, "id")
        if (
            key not in originals
            or key in seen
            or row.get("source_sha256") != digest(originals[key])
        ):
            raise ValueError("Review contains an unknown, changed or repeated source.")
        seen.add(key)
        if row.get("decision") == "exclude":
            excluded.append(key)
            continue
        if row.get("decision") != "confirmed":
            raise ValueError("Record confirmed or exclude for every document.")
        fields = {k: label(row, k) for k in REQUIRED}
        fields.update({k: label(row, k) for k in OPTIONAL if row.get(k)})
        if ("event" in fields) != ("event_reference" in fields):
            raise ValueError(
                "A known event requires its independently reviewed reference."
            )
        confirmed.append(
            {**originals[key], **fields, "source_sha256": digest(originals[key])}
        )
    if seen != originals.keys() or not confirmed:
        raise ValueError("Review every original and confirm at least one.")
    return {
        **{k: label(manifest, k) for k in ("version", "language", "population")},
        "message_genres": manifest.get("message_genres", []),
        "provenance": "synthetic"
        if manifest.get("provenance") == "synthetic"
        else "verified",
        "reviewer": reviewer,
        "excluded_document_ids": sorted(excluded),
        "documents": confirmed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Local JSON source manifest")
    parser.add_argument("--review", help="Completed independent review worksheet")
    args = parser.parse_args()
    try:
        manifest = read(args.source)
        result = (
            assemble(manifest, read(args.review))
            if args.review
            else worksheet(sources(manifest))
        )
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
