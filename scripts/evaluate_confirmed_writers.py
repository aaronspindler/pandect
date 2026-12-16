"""Replay local writing comparisons from one JSON manifest on standard input."""

import argparse
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

from scripts.evaluate_conversation_writer_ranking import score_roster
from text.analysis.shared import WORD

MAX_CORPUS_BYTES = 2 * 1024 * 1024


def _read_corpus(stream):
    data = stream.read(MAX_CORPUS_BYTES + 1)
    if len(data) > MAX_CORPUS_BYTES:
        raise ValueError("The JSON manifest exceeds 2 MiB.")
    return json.loads(data)


def _panel(corpus):
    from text.analysis.pair_corpus import label, read_examples, source_groups
    from text.analysis.writing_samples import MAX_MESSAGE_CHARS, MAX_PEOPLE

    if isinstance(corpus, dict) and isinstance(corpus.get("documents"), list):
        if len(corpus["documents"]) > MAX_PEOPLE * 9:
            raise ValueError("The writer panel accepts at most 108 documents.")
    metadata, rows = read_examples(corpus)
    metadata["channel"] = label(corpus, "channel")
    if metadata["provenance"] != "verified":
        raise ValueError("Use independently confirmed writing only.")
    roles = {}
    for record in corpus["documents"]:
        label(record, "author_reference")
        if (
            record.get("exclusions")
            or len(record["text"]) > MAX_MESSAGE_CHARS
            or label(record, "id") == "paste"
        ):
            raise ValueError(
                "Use unmarked passages up to 2,048 characters and reserve ID paste."
            )
        roles[label(record, "id")] = label(record, "role")

    questions, histories = {}, defaultdict(list)
    for row in rows:
        role = roles[row.document.id]
        if role == "question" and row.author not in questions:
            questions[row.author] = row
        elif role == "reference":
            histories[row.author].append(row)
        else:
            raise ValueError("Choose one question and separate references per writer.")
    if (
        not 3 <= len(questions) <= MAX_PEOPLE
        or questions.keys() != histories.keys()
        or any(len(refs) > 8 for refs in histories.values())
    ):
        raise ValueError("Use 3–12 writers with one question and 1–8 references each.")
    groups = source_groups(rows)
    if {groups[r.document.id] for r in questions.values()} & {
        groups[r.document.id] for refs in histories.values() for r in refs
    }:
        raise ValueError("A context or copy group crosses question and reference sets.")
    inventory = {
        r.document.id: r.document.summary()
        | dict(
            role=roles[r.document.id],
            author=r.author,
            genre=r.genre,
            topic=r.topic,
            context=r.conversation,
        )
        for r in rows
    }
    return metadata, inventory, questions, histories


def _variants(question, rival):
    """Retain exact original ranges. The copy control appends one space and a run."""
    words = list(WORD.finditer(question.text))
    if len(words) < 36:
        raise ValueError("Each question needs at least 36 words before exclusions.")
    for start, end in rival.ranges:
        run = list(WORD.finditer(rival.text, start, end))
        if len(run) >= 8:
            a, b = run[0].start(), run[7].end()
            break
    else:
        raise ValueError("The same-topic rival needs eight contiguous usable words.")
    short = question.text[: words[17].end()]
    base = question.text[: words[35].end()]
    yield "short", short, words[9].start(), None
    yield "base", base, words[18].start(), None
    yield (
        "copy",
        base + " " + rival.text[a:b],
        words[18].start(),
        {
            "source": rival.id,
            "start": a,
            "end": b,
            "insert_at": len(base) + 1,
        },
    )
    yield "whole", question.text, words[len(words) // 2].start(), None


def _snapshot(row, role):
    return {
        "id": row.document.id,
        "kind": "text",
        "writer": row.author if role == "reference" else "questioned",
        "context": ["text", row.conversation],
        "writing_type": row.genre,
        "attribution": "confirmed",
        "writing_role": role,
    }


def _search(question, histories):
    from text.analysis.writing_match import compare_writing

    rows = [r for refs in histories.values() for r in refs]
    search = score_roster(
        [_snapshot(question, "sample")],
        [_snapshot(r, "reference") for r in rows],
        histories,
        {r.document.id: r for r in [question, *rows]},
    )
    quick = compare_writing(
        question.document.text,
        {
            author: [(r.conversation, r.document.text) for r in refs]
            for author, refs in histories.items()
        },
    )
    return {"quick": quick, "search": search}


def _sequence(question, split, histories):
    from text.analysis.writer_sequence import SequenceMessage, compare_sequence

    body = question.document.text
    return compare_sequence(
        [
            SequenceMessage(part, question.conversation, None)
            for part in (body[:split], body[split:])
        ],
        {
            author: [
                SequenceMessage(r.document.text, r.conversation, None) for r in refs
            ]
            for author, refs in histories.items()
        },
        question.conversation,
    )


def _pair(question, reference):
    """Keep the measured contrasts and their exact offsets without exporting prose."""
    from text.analysis.pair_comparison import compare_documents

    result = compare_documents([question], [reference])
    linguistics = result.pop("linguistics")
    result["linguistic_version"] = linguistics["version"]
    result["cautions"] = [row["code"] for row in linguistics["cautions"]]
    observations = []
    for finding in linguistics["findings"]:
        entry = {
            k: finding[k]
            for k in ("feature", "label", "denominator_label", "relevance", "sparse")
        }
        for side in ("left", "right"):
            counts = finding[side]
            example = counts["example"]
            entry[side] = {
                "count": counts["count"],
                "denominator": counts["denominator"],
                "example": example and [example["start"], example["observation_end"]],
                "is_occurrence": example and example["is_occurrence"],
            }
        observations.append(entry)
    return result | {"observations": observations}


def _counts(trials):
    """Separate supported leads, descriptive directions and unrankable samples."""
    counts = defaultdict(lambda: defaultdict(Counter))
    for trial in trials:
        cells = counts[trial["variant"]]

        def direction(leader, donor=trial["author"]):
            if leader is None:
                return "withheld"
            return "correct" if leader == donor else "wrong"

        comparisons = {"sequence": trial["sequence"]}
        for roster in ("present", "absent"):
            comparisons[f"quick_{roster}"] = trial[roster]["quick"]
            search = trial[roster]["search"]
            outcome = direction(search["nearest_id"])
            if search["comparison"]["status"] == "unavailable":
                outcome = "unavailable"
            cells[f"search_{roster}"][outcome] += 1
        for method, result in comparisons.items():
            outcome = direction(result["leader_id"] or result.get("nearest_id"))
            if result["status"] == "insufficient" or (
                method == "sequence" and result["rows"][0]["distance"] is None
            ):
                outcome = "unavailable"
            elif result["status"] != "supported" and outcome != "withheld":
                outcome = "descriptive_" + outcome
            cells[method][outcome] += 1

        same, different = trial["pairs"]["same"], trial["pairs"]["different"]
        for key in ("char_cosine", "ppm_mean", "style_distance"):
            a, b = (r["measurements"]["scores"][key] for r in (same, different))
            if not same["adequate"] or not different["adequate"] or None in (a, b):
                closer = "unavailable"
            elif a == b:
                closer = "tie"
            else:
                wins = a > b if key == "char_cosine" else a < b
                closer = "same" if wins else "different"
            cells[key][closer] += 1
    return counts


def evaluate(corpus):
    from core.analysis.operations import OPERATIONS
    from text.analysis import writing_match
    from text.analysis.pair_linguistics import prepare_document

    metadata, inventory, questions, histories = _panel(corpus)
    authors = sorted(questions)
    trials = []
    for i, donor in enumerate(authors):
        original = questions[donor]
        others = authors[i + 1 :] + authors[:i]
        own = [r for r in histories[donor] if r.topic != original.topic]
        rivals = [r for w in others for r in histories[w] if r.topic == original.topic]
        if not own or not rivals:
            raise ValueError("Need cross-topic own and same-topic other references.")
        rival = rivals[0]
        absent = {author: histories[author] for author in others}
        both = {donor: histories[donor], rival.author: histories[rival.author]}
        for variant, body, split, copy in _variants(original.document, rival.document):
            sample = prepare_document(original.document.id, body)
            question = replace(original, document=sample)
            trials.append(
                {
                    "author": donor,
                    "rival": rival.author,
                    "variant": variant,
                    "sample": sample.summary(),
                    "split": split,
                    "copy": copy,
                    "present": _search(question, histories),
                    "absent": _search(question, absent),
                    "sequence": _sequence(question, split, both),
                    "pairs": {
                        "same": _pair(sample, own[0].document),
                        "different": _pair(sample, rival.document),
                    },
                }
            )
    return {
        "corpus": metadata,
        "sha256": hashlib.sha256(
            json.dumps(corpus, sort_keys=True).encode()
        ).hexdigest(),
        "quick_code_sha256": hashlib.sha256(
            Path(writing_match.__file__).read_bytes()
        ).hexdigest(),
        "search_version": OPERATIONS["full_writing_search"].version,
        "inventory": inventory,
        "references": {
            w: [r.document.id for r in refs] for w, refs in histories.items()
        },
        "counts": _counts(trials),
        "trials": trials,
    }


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    os.environ.update(
        DJANGO_SETTINGS_MODULE="config.tests.settings", PANDECT_AIRGAP="true"
    )
    django.setup()
    try:
        report = evaluate(_read_corpus(sys.stdin.buffer))
    except (ValueError, RecursionError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
