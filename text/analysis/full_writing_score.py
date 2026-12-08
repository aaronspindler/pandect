"""Score one questioned sample against the complete frozen writing inventory."""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from copy import deepcopy
from itertools import batched, groupby

from django.conf import settings
from django.db.models import F, Func, IntegerField

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.evidence.queries import scoped_evidence
from text.analysis.attributed_sources import source_batches
from text.analysis.authorship_features import (
    METHODS,
    WriterProfile,
    WritingMeasurer,
    rank_author_methods,
)
from text.analysis.authorship_ranking import TIE_TOLERANCE, combine_author_ranks
from text.analysis.pair_methods import MAX_BUNDLE_DOCS
from text.analysis.shared import spread_indices
from text.analysis.writing_copy_index import REFERENCE, SAMPLE, CopyIndex, segments

MAX_OMISSION_CONTEXTS = 8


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


def _context(row):
    return tuple(row.get("context", ())), row.get("writing_type", "")


def _context_profiles(originals, measurer):
    for key, rows in groupby(originals, key=lambda original: _context(original[0])):
        context = WriterProfile()
        for _, body in rows:
            context.add_group(measurer.measure_document(segments(body)))
        yield key, context


def _profile(originals, measurer):
    profile = WriterProfile()
    for _, context in _context_profiles(originals, measurer):
        profile.add_group(context)
    return profile


def _inspection(rows, eligible):
    contexts = defaultdict(list)
    originals = set()
    for row in rows:
        original = row.get("kind"), row.get("evidence_id") or row["id"]
        if row["id"] in eligible and original not in originals:
            contexts[_context(row)].append(row["id"])
            originals.add(original)
    groups = list(contexts.values())
    available = sum(map(len, groups))
    if len(groups) > MAX_BUNDLE_DOCS:
        groups = [groups[i] for i in spread_indices(len(groups), MAX_BUNDLE_DOCS)]
    slots = [0] * len(groups)
    remaining = min(available, MAX_BUNDLE_DOCS)
    while remaining:
        for i, group in enumerate(groups):
            if remaining and slots[i] < len(group):
                slots[i] += 1
                remaining -= 1
    return [
        group[i]
        for group, n in zip(groups, slots, strict=True)
        for i in spread_indices(len(group), n)
    ], available


def _compare_references(case, references, candidates, query, measurer, update_progress):
    origins = defaultdict(Counter)
    rows = sorted(references, key=lambda row: (row["writer"], _context(row)))

    def originals():
        for measured, (row, body) in enumerate(_originals(case, rows), 1):
            origins[row["writer"]][(row["writing_type"], row["attribution"])] += 1
            if measured % 256 == 0:
                update_progress(48 + 45 * measured // len(rows))
            yield row, body

    def profiles():
        unmeasured = set(candidates)
        for writer, rows in groupby(
            originals(), key=lambda source: source[0]["writer"]
        ):
            unmeasured.remove(writer)
            yield writer, _profile(rows, measurer)
        for writer in sorted(unmeasured):
            yield writer, WriterProfile()

    return combine_author_ranks(rank_author_methods(query, profiles())), origins


def _reference_omissions(case, query, measurer, report, rows, update_progress):
    """Compare the first-ranked person's reduced profiles to the original roster."""
    first_sources = {}
    for row in rows:
        first_sources.setdefault(_context(row), row["id"])
    contexts = sorted(first_sources)
    selected = [
        contexts[i]
        for i in spread_indices(
            len(contexts), min(MAX_OMISSION_CONTEXTS, len(contexts))
        )
    ]
    base = WriterProfile()
    groups = {}

    def originals():
        for i, original in enumerate(_originals(case, sorted(rows, key=_context)), 1):
            if i % 256 == 0:
                update_progress(93 + 4 * i // len(rows))
            yield original

    # Omitting the sole context leaves no writing to score. All other trials
    # share a single pass over this writer.
    if len(contexts) > 1:
        for key, group in _context_profiles(originals(), measurer):
            if key in selected:
                groups[key] = group
            else:
                base.add_group(group)

    def reduced_profiles():
        for i, omitted in enumerate(selected):
            reduced = deepcopy(base)
            for key, group in groups.items():
                if key != omitted:
                    reduced.add_group(group)
            yield i, reduced

    scores = rank_author_methods(query, reduced_profiles())
    winner = report["ranked"][0]
    gaps = [dict() for _ in selected]
    for method in METHODS:
        best_other = max(
            r["method_scores"][method]["score"]
            for r in report["ranked"]
            if r["person_id"] != winner["person_id"] and method in r["method_scores"]
        )
        for row in scores[method]["ranked"]:
            gaps[int(row["person_id"])][method] = row["style_match"] - best_other

    omissions = []
    counts = {"retained": 0, "lost": 0, "insufficient": 0}
    for (context, kind), margin in zip(selected, gaps, strict=True):
        if len(margin) < len(METHODS):
            status = "insufficient"
        elif all(gap > TIE_TOLERANCE for gap in margin.values()):
            status = "retained"
        else:
            status = "lost"
        counts[status] += 1
        omissions.append(
            {
                "context": list(context),
                "writing_type": kind,
                "source_id": first_sources[context, kind],
                "status": status,
                "method_gaps": margin,
            }
        )
    return {
        "total_contexts": len(contexts),
        "tested_contexts": len(selected),
        **counts,
        "omissions": omissions,
    }


def score_full_writing(case, scope, inputs, update_progress):
    measurer = WritingMeasurer(scope["masked_names"])
    samples = (
        [{"id": "paste"}] if scope["pasted_text"] else inputs[: scope["sample_count"]]
    )
    references = [row for row in inputs if row["writing_role"] == "reference"]
    with closing(sqlite3.connect("")) as db:
        index = CopyIndex(db, samples, references)
        size = 0
        for i, (_, body) in enumerate(_sample_originals(case, scope, inputs)):
            size += len(body.encode())
            if size > settings.PANDECT_ANALYSIS_MAX_BYTES:
                raise AnalysisError("source_material_limit")
            index.add(SAMPLE, i, body)
        for i, (_, body) in enumerate(_originals(case, references)):
            index.add(REFERENCE, i, body)
            if (i + 1) % 256 == 0:
                update_progress(5 + 43 * (i + 1) // len(references))
        if index.short_references:
            for i, (_, body) in enumerate(_sample_originals(case, scope, inputs)):
                index.check_short_references(i, body)
        retained, copy_groups, counts = index.retained()
        sample_copy_count = len(index.usable[SAMPLE]) - len(retained[0])
        inspectable = [
            {rows[i]["id"] for i in kept if i in eligible}
            for rows, kept, eligible in zip(
                index.rows, retained, index.inspectable, strict=True
            )
        ]

    update_progress(48)
    kept_samples = [samples[i] for i in retained[0]]
    kept_refs = [references[i] for i in retained[1]]
    if scope["pasted_text"]:
        originals = ((row, scope["pasted_text"]) for row in kept_samples)
    else:
        originals = _originals(case, sorted(kept_samples, key=_context))
    query = _profile(originals, measurer)
    report, origins = _compare_references(
        case, kept_refs, scope["candidates"], query, measurer, update_progress
    )
    by_writer = defaultdict(list)
    for row in kept_refs:
        by_writer[row["writer"]].append(row)
    if (
        report["ranked"]
        and report["ranked"][0]["combined_rank"] == 1
        and not report["full_sample_tied"]
    ):
        winner = report["ranked"][0]["person_id"]
        report["comparison"]["reference_omissions"] = _reference_omissions(
            case, query, measurer, report, by_writer[winner], update_progress
        )
    for row in (*report["ranked"], *report["excluded"]):
        writer = row["person_id"]
        inspection_ids, eligible = _inspection(by_writer[writer], inspectable[1])
        row.update(
            available=scope["candidates"][writer],
            examples=inspection_ids[:3]
            or [item["id"] for item in by_writer[writer][:3]],
            coverage=[
                {"source_type": kind, "attribution": basis, "count": count}
                for (kind, basis), count in sorted(origins[writer].items())
            ],
            inspection_ids=inspection_ids,
            inspection_eligible=eligible,
            copy_count=counts[writer]["copy_count"],
            ambiguous_count=counts[writer]["ambiguous_count"],
            sample_overlap_count=counts[writer]["sample_overlap_count"],
        )
        if "distance" in row:
            row["distance"] = round(row["distance"], 6)
            row["style_match"] = round(row["style_match"], 3)
    inspection_ids, eligible = _inspection(kept_samples, inspectable[0])
    report.update(
        probability=None,
        probability_reason=(
            "A same-author probability requires calibration on comparable searches, "
            "including cases where the writer is absent."
        ),
        sample_words=query.words,
        sample_used=query.passages,
        sample_source_ids=[row["id"] for row in kept_samples if row["id"] != "paste"],
        sample_copy_count=sample_copy_count,
        inspection_sample_ids=inspection_ids,
        sample_inspection_eligible=eligible,
        reference_count=len(references),
        reference_source_ids=[row["id"] for row in kept_refs],
        copy_groups=copy_groups,
        text_exclusions=index.text_exclusions,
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
