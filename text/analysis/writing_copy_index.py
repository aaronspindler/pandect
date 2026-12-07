"""Identify dependent writing in a frozen inventory without comparing every pair."""

import json
import sqlite3
from collections import Counter, defaultdict
from hashlib import blake2b
from itertools import batched, chain
from unicodedata import normalize

from core.analysis.errors import AnalysisError
from core.analysis.result_validation import MAX_RESULT_BYTES
from text.analysis.authorship_features import fingerprint
from text.analysis.contact_search_score import (
    _composed_of_short_messages,
    _contained_messages,
)
from text.analysis.pair_linguistics import COPY_WORDS, DocumentGroups, included_ranges
from text.analysis.pair_methods import MAX_DOCUMENT_CHARS
from text.analysis.shared import WORD

COPY_INDEX_BYTES = 512 * 1024 * 1024
SAMPLE, REFERENCE = range(2)


def segments(body):
    ranges, _ = included_ranges(body)
    return (body[a:b] for a, b in ranges)


def _tokens(text):
    return tuple(
        match.group().casefold().replace("’", "'")
        for match in WORD.finditer(normalize("NFC", text))
    )


def _word_runs(parts):
    return [words for segment in parts if (words := _tokens(segment))]


def _fingerprints(body, runs):
    yield b"r" + blake2b(body.encode(), digest_size=16).digest()
    # Empty fields distinguish an excluded span from adjacent original words.
    yield b"w" + fingerprint(chain.from_iterable((*run, "") for run in runs))
    for run in runs:
        for start in range(len(run) - COPY_WORDS + 1):
            yield b"p" + fingerprint(run[start : start + COPY_WORDS])


class CopyIndex:
    """Keep one owner per digest and side on disk, plus scalar state per original."""

    def __init__(self, db, sample_rows, reference_rows):
        self.db = db
        self.rows = (sample_rows, reference_rows)
        self.groups = [DocumentGroups(len(rows)) for rows in self.rows]
        self.usable = [[], []]
        self.inspectable = [set(), set()]
        self.text_exclusions = {}
        self.exclusion_bytes = 0
        self.sample_overlap = {}
        self.short_sample = defaultdict(dict)
        self.tiny_sample = defaultdict(dict)
        self.short_references = defaultdict(dict)
        page_bytes = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count = {COPY_INDEX_BYTES // page_bytes}")
        db.execute(
            """CREATE TABLE wording (digest BLOB, side INTEGER, member INTEGER,
               PRIMARY KEY (digest, side)) WITHOUT ROWID"""
        )

    def add(self, side, i, body):
        ranges, exclusions = included_ranges(body)
        if exclusions:
            source = self.rows[side][i]["id"]
            entries = {source: list(exclusions)}
            self.exclusion_bytes += len(json.dumps(entries).encode())
            if self.exclusion_bytes > MAX_RESULT_BYTES:
                raise AnalysisError("result_limit")
            self.text_exclusions.update(entries)
        parts = tuple(body[a:b] for a, b in ranges)
        runs = _word_runs(parts)
        if not runs:
            return
        self.usable[side].append(i)
        if len(body) <= MAX_DOCUMENT_CHARS:
            self.inspectable[side].add(i)
        try:
            self._link_fingerprints(side, i, body, runs)
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_FULL:
                raise AnalysisError("source_material_limit") from error
            raise
        if side == SAMPLE:
            self._short_sample(i, parts, runs)
        else:
            self._short_reference(i, runs)

    def _link_fingerprints(self, side, i, body, runs):
        for keys in batched(_fingerprints(body, runs), 300, strict=False):
            keys = tuple(dict.fromkeys(keys))
            slots = ",".join("?" for _ in keys)
            owners = self.db.execute(
                f"SELECT DISTINCT side, member FROM wording WHERE digest IN ({slots})",
                keys,
            )
            for owner_side, member in owners:
                if owner_side == side:
                    self.groups[side].join(i, member)
                else:
                    self.sample_overlap[i] = min(
                        member, self.sample_overlap.get(i, member)
                    )
            self.db.executemany(
                "INSERT OR IGNORE INTO wording VALUES (?, ?, ?)",
                ((key, side, i) for key in keys),
            )

    def _short_sample(self, i, parts, runs):
        if self.rows[SAMPLE][i]["id"] == "paste":
            units = (
                _tokens(line) for segment in parts for line in segment.splitlines()
            )
        else:
            units = runs if len(runs) == 1 else ()
        for words in units:
            if 0 < len(words) < COPY_WORDS:
                table = self.tiny_sample if len(words) < 4 else self.short_sample
                table[len(words)].setdefault(words, i)

    def _short_reference(self, i, runs):
        if len(runs) == 1 and len(runs[0]) < COPY_WORDS:
            self.short_references[len(runs[0])].setdefault(fingerprint(runs[0]), i)
        for run in runs:
            if phrase := next(_contained_messages(run, self.short_sample), None):
                self.sample_overlap[i] = self.short_sample[len(phrase)][phrase]
                break
        else:
            if all(_composed_of_short_messages(run, self.tiny_sample) for run in runs):
                phrase = next(_contained_messages(runs[0], self.tiny_sample))
                self.sample_overlap[i] = self.tiny_sample[len(phrase)][phrase]

    def check_short_references(self, i, body):
        for run in _word_runs(segments(body)):
            for width, owners in self.short_references.items():
                for start in range(len(run) - width + 1):
                    owner = owners.get(fingerprint(run[start : start + width]))
                    if owner is not None:
                        self.sample_overlap.setdefault(owner, i)

    def retained(self):
        retained = [[], []]
        trail = []
        counts = defaultdict(Counter)
        for side, indices in enumerate(self.usable):
            rows = self.rows[side]
            components = defaultdict(list)
            for i in indices:
                components[self.groups[side].find(i)].append(i)
            for members in components.values():
                first = members[0]
                sample_ids = []
                if side == REFERENCE:
                    sample_ids = [
                        self.rows[SAMPLE][i]["id"]
                        for i in sorted(
                            {
                                self.sample_overlap[i]
                                for i in members
                                if i in self.sample_overlap
                            }
                        )
                    ]
                if sample_ids:
                    reason, counter, omitted = (
                        "sample_overlap",
                        "sample_overlap_count",
                        members,
                    )
                elif (
                    side == REFERENCE and len({rows[i]["writer"] for i in members}) > 1
                ):
                    reason, counter, omitted = (
                        "multiple_writers",
                        "ambiguous_count",
                        members,
                    )
                else:
                    retained[side].append(first)
                    reason, counter, omitted = "copy_linked", "copy_count", members[1:]
                if not omitted:
                    continue
                member_ids = [rows[i]["id"] for i in members]
                trail.append(
                    {
                        "reason": reason,
                        "representative": rows[first]["id"],
                        "sample_ids": member_ids if side == SAMPLE else sample_ids,
                        "reference_ids": member_ids if side == REFERENCE else [],
                    }
                )
                if side == REFERENCE:
                    for i in omitted:
                        counts[rows[i]["writer"]][counter] += 1
        return retained, trail, counts
