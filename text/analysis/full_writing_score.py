"""Score one questioned sample against the complete frozen writing inventory."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from itertools import batched, groupby

from django.conf import settings
from django.db.models import F, Func, IntegerField

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.evidence.queries import scoped_evidence
from text.analysis.attributed_sources import source_batches
from text.analysis.authorship_features import (
    FORWARDED_BOUNDARY,
    WriterProfile,
    WritingAggregate,
    WritingMeasurer,
    fingerprint,
    rank_author_methods,
)
from text.analysis.authorship_ranking import combine_author_ranks
from text.analysis.contact_search_score import (
    _composed_of_short_messages,
    _contained_messages,
    _overlaps_sample,
)


def _originals(case, rows, *, saved=False):
    from text.analysis.written_communication import reopen_written_reference

    limit = settings.PANDECT_ANALYSIS_MAX_TEXT
    for native, records in groupby(rows, key=lambda row: row["kind"] == "text-message"):
        if native:
            for batch in batched(records, 128, strict=False):
                ids = [row["evidence_id"] for row in batch]
                too_long = (
                    scoped_evidence(case, "text-message")
                    .filter(pk__in=ids)
                    .alias(
                        writing_bytes=Func(
                            F("body"),
                            function="octet_length",
                            output_field=IntegerField(),
                        )
                    )
                    .filter(writing_bytes__gt=limit)
                )
                if too_long.exists():
                    raise AnalysisError("source_material_limit")
                snapshots = iter(batch)
                for group in source_batches(case, {}, batch):
                    for source in group:
                        yield next(snapshots), source.text
        else:
            for row in records:
                span = row["written"]
                if span["end"] - span["start"] > limit:
                    raise AnalysisError("source_material_limit")
                body = reopen_written_reference(case, row, saved=saved).text
                if len(body.encode("utf-8")) > limit:
                    raise AnalysisError("source_material_limit")
                yield row, body


def _sample_originals(case, scope, inputs):
    if scope["pasted_text"]:
        yield {"id": "paste"}, scope["pasted_text"]
    else:
        yield from _originals(case, inputs[: scope["sample_count"]])


def _sample(db, case, scope, inputs, measurer):
    size = 0
    result = WritingAggregate()
    retained = set()
    short = defaultdict(set)
    tiny = defaultdict(set)
    for row, body in _sample_originals(case, scope, inputs):
        size += len(body.encode("utf-8"))
        if size > settings.PANDECT_ANALYSIS_MAX_BYTES:
            raise AnalysisError("source_material_limit")
        features = measurer.measure(body)
        if not features.tokens:
            continue
        exact = fingerprint(features.tokens)
        if (
            db.execute(
                "INSERT OR IGNORE INTO sample_exact (digest) VALUES (?)", (exact,)
            ).rowcount
            != 1
        ):
            continue
        db.executemany(
            "INSERT OR IGNORE INTO sample_wording (digest) VALUES (?)",
            ((fingerprint(key),) for key in features.copy_keys if len(key) == 8),
        )
        if row["id"] == "paste":
            # The score covers the whole paste. Retain the individual lines
            # for copy checks so joined replies cannot enter both sides.
            if marker := FORWARDED_BOUNDARY.search(body):
                body = body[: marker.start()]
            units = (measurer.measure(line).tokens for line in body.splitlines())
        else:
            units = (features.tokens,)
        for words in units:
            if 0 < len(words) < 8:
                (tiny if len(words) < 4 else short)[len(words)].add(words)
        result.add(features)
        retained.add(row["id"])
    return result, retained, short, tiny


def _index_references(db, case, inputs, measurer, short, tiny, update_progress):
    short_references = defaultdict(set)
    for index, (row, body) in enumerate(_originals(case, iter(inputs)), start=1):
        features = measurer.measure(body)
        if features.tokens:
            exact = fingerprint(features.tokens)
            if (
                not db.execute(
                    "SELECT 1 FROM sample_exact WHERE digest = ?", (exact,)
                ).fetchone()
                and not _overlaps_sample(
                    db,
                    (fingerprint(key) for key in features.copy_keys if len(key) == 8),
                )
                and not any(_contained_messages(features.tokens, short))
                and not _composed_of_short_messages(features.tokens, tiny)
            ):
                if len(features.tokens) < 8:
                    short_references[len(features.tokens)].add(features.tokens)
                # Keep an original's identity without its writing. Ambiguous
                # copied wording contributes to no writer's profile.
                db.execute(
                    """
                    INSERT INTO measurements VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(digest) DO UPDATE SET writer = NULL
                    WHERE measurements.writer != excluded.writer
                    """,
                    (
                        exact,
                        row["writer"],
                        dumps_context(row["context"]),
                        row["writing_type"],
                        row["id"],
                    ),
                )
        if index % 256 == 0:
            update_progress(5 + 43 * index // len(inputs))
    return short_references


def dumps_context(context):
    return json.dumps(context, ensure_ascii=False, separators=(",", ":"))


def _reference_context(original):
    row, _ = original
    return tuple(row["context"]), row["writing_type"]


def _compare_references(
    db, case, references, candidates, query, measurer, update_progress
):
    origins = defaultdict(Counter)
    examples = defaultdict(list)
    values = db.execute(
        """SELECT source_id FROM measurements WHERE writer IS NOT NULL
           ORDER BY writer, context, kind, source_id"""
    )
    retained = [source_id for (source_id,) in values]
    references_by_id = {row["id"]: row for row in references}
    # Reopen the selected originals in batches. Hold character counts only for
    # the current context and normalized profiles, never for every message.
    originals = _originals(case, (references_by_id[key] for key in retained))

    def profiles():
        measured = 0
        unmeasured = set(candidates)
        for writer, writer_originals in groupby(
            originals, key=lambda original: original[0]["writer"]
        ):
            profile = WriterProfile()
            for (_, kind), rows in groupby(writer_originals, key=_reference_context):
                group = WritingAggregate()
                for row, body in rows:
                    group.add(measurer.measure(body))
                    origins[writer][(kind, row["attribution"])] += 1
                    if len(examples[writer]) < 3:
                        examples[writer].append(row["id"])
                    measured += 1
                    if measured % 256 == 0:
                        update_progress(48 + 49 * measured // len(retained))
                profile.add_group(group)
            unmeasured.remove(writer)
            yield writer, profile
        for writer in unmeasured:
            yield writer, WriterProfile()

    report = combine_author_ranks(rank_author_methods(query, profiles()))
    coverage = {
        writer: {
            "available": candidates[writer],
            "examples": examples[writer],
            "coverage": [
                {"source_type": kind, "attribution": basis, "count": count}
                for (kind, basis), count in sorted(origins[writer].items())
            ],
        }
        for writer in candidates
    }
    return report, coverage, retained


def score_full_writing(case, scope, inputs, update_progress):
    measurer = WritingMeasurer(scope["masked_names"])
    copy_measurer = WritingMeasurer(methods=("writing_habits",))
    references = [row for row in inputs if row["writing_role"] == "reference"]
    with closing(sqlite3.connect("")) as db:
        db.executescript(
            """
            CREATE TABLE sample_exact (digest BLOB PRIMARY KEY) WITHOUT ROWID;
            CREATE TABLE sample_wording (digest BLOB PRIMARY KEY) WITHOUT ROWID;
            CREATE TABLE measurements (
                digest BLOB PRIMARY KEY, writer TEXT, context TEXT,
                kind TEXT, source_id TEXT
            ) WITHOUT ROWID;
            """
        )
        query, sample_ids, short, tiny = _sample(db, case, scope, inputs, measurer)
        short_references = _index_references(
            db, case, references, copy_measurer, short, tiny, update_progress
        )
        if short_references:
            for _, body in _sample_originals(case, scope, inputs):
                tokens = copy_measurer.measure(body).tokens
                db.executemany(
                    "DELETE FROM measurements WHERE digest = ?",
                    (
                        (fingerprint(phrase),)
                        for phrase in _contained_messages(tokens, short_references)
                    ),
                )
        update_progress(48)
        report, coverage, retained = _compare_references(
            db, case, references, scope["candidates"], query, measurer, update_progress
        )
    for row in (*report["ranked"], *report["excluded"]):
        row.update(coverage[row["person_id"]])
        if "distance" in row:
            row["distance"] = round(row["distance"], 6)
            row["style_match"] = round(row["style_match"], 3)
    report.update(
        sample_words=query.words,
        sample_used=query.passages,
        sample_source_ids=sorted(sample_ids - {"paste"}),
        reference_count=len(references),
        reference_source_ids=retained,
    )
    update_progress(98)
    return output(
        report["reason"],
        metrics={
            "sources_examined": len(references),
            "people_compared": len(report["ranked"]),
        },
        warnings=[
            "Writing resemblance can suggest an investigative lead. "
            "The writer may be absent from the case."
        ],
        outcome="complete" if report["ranked"] else "insufficient",
    ) | {"full_writing_search": report}
