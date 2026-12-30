"""Search saved method outcomes and measurements, including zero-finding results."""

from heapq import nsmallest
from itertools import batched

from django.core.exceptions import ValidationError
from django.db.models import F, Q
from django.db.models.expressions import RawSQL
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from core.analysis.errors import AnalysisError
from core.analysis.operations import OPERATIONS
from core.analysis.published import successful_results
from core.evidence.queries import active_at_cutoff, scoped_evidence
from text.analysis.attributed_sources import verify_saved_membership, writing_scope

from . import corpus
from .reports import read_timing_material


def eligible_results(case):
    return (
        successful_results(case)
        .filter(run__operation__in=OPERATIONS)
        .exclude(
            run__operation__in=(
                "full_writing_search",
                "qr_codes",
                "image_similarity",
                "email_attachments",
                "bagit_receipt",
                "droid_report",
                "event_notices",
                "travel_history",
                "email_references",
                "exhibit_inventory",
            )
        )
        .exclude(run__parameters__contains={"_search_generation": "briefs"})
        .exclude(run__operation="source_dependence", run__method_version="2")
    )


def overlapping_results(results, case, locators):
    """Use the immutable input manifest, including unquoted members of large reports."""
    original_ids = {
        (loc["kind"], loc["pk"]) for loc in locators if loc["surface"] == "original"
    }
    report_ids = [loc["pk"] for loc in locators if loc["surface"] == "report"]
    origin_results = {
        loc["result_id"]
        for loc in locators
        if loc["surface"] in ("finding", "passage") and loc.get("result_id")
    }
    match = Q(pk__in=origin_results)
    for kind, key in original_ids:
        match |= Q(run__inputs__contains=[{"kind": kind, "evidence_id": str(key)}])
    if report_ids:
        # The run-input GIN index supports containment without expanding every
        # candidate run in Python. Both the prior and later selections are case scoped.
        match |= Q(
            run_id__in=RawSQL(
                """
            SELECT later.id
              FROM core_analysisresult old
              JOIN core_analysisrun r ON r.id=old.run_id AND r.case_id=old.case_id
              CROSS JOIN LATERAL jsonb_array_elements(r.inputs) AS source
              JOIN core_analysisrun later ON later.case_id=r.case_id AND
                   later.inputs @> jsonb_build_array(jsonb_build_object(
                       'kind',source->>'kind','evidence_id',source->>'evidence_id'))
             WHERE old.id=ANY(%s::uuid[]) AND old.case_id=%s
            """,
                [report_ids, case.pk],
            )
        )
    return results.filter(match)


def read_analysis_material(
    case,
    result_id,
    start,
    size,
    *,
    through=None,
    strict_storage=False,
    check_files=True,
    historical=False,
):
    if through is None and not historical:
        through = timezone.now()
    results = eligible_results(case).filter(pk=result_id)
    if through:
        results = results.filter(created_at__lte=through)
    result = (
        results.select_related("run")
        .defer("data", "provenance", "run__inputs", "run__parameters")
        .annotate(measurements=F("report_index__text"))
        .first()
    )
    if result is None:
        return None
    run = result.run
    if run.operation == "comm_patterns":
        return read_timing_material(case, result_id, start, size, through=through)
    if result.measurements is None:
        return None
    scope = (
        writing_scope(run.operation, run.parameters)
        if run.operation in {"style_profiles", "style_change"}
        else None
    )
    if scope:
        if through and not corpus.active_result_links(case, through, [result.pk]):
            return None
        inputs = run.inputs
        try:
            verify_saved_membership(case, scope, inputs, result.pk)
            if through:
                # The 64 dependency links below are only a citation sample.
                messages = active_at_cutoff(
                    scoped_evidence(case, "text-message"), "text-message", through
                )
                for page in batched(inputs, 500, strict=False):
                    keys = [source["evidence_id"] for source in page]
                    if messages.filter(pk__in=keys).count() != len(page):
                        return None
            members = nsmallest(
                64, ((source["kind"], source["evidence_id"]) for source in inputs)
            )
        except AnalysisError, Http404, ValidationError, TypeError, KeyError, ValueError:
            return None
        selected_count = len(inputs)
    else:
        sources = corpus.result_sources(
            case,
            result,
            include_archived=False,
            through=through,
            strict_storage=strict_storage,
            check_files=check_files,
            with_content=run.operation in {"style_profiles", "style_change"},
        )
        members = sorted({(source.kind, str(source.item.pk)) for source in sources})[
            :64
        ]
        selected_count = len(sources)
    if not selected_count:
        return None
    method = OPERATIONS[run.operation].label
    _, _, measures = result.measurements.partition("\n")
    ranges = []
    heading = corpus.lines(
        [
            ("Method", method),
            ("Method version", run.method_version),
            ("Outcome", run.get_status_display()),
            ("Selected inputs", selected_count),
        ],
        value_ranges=ranges,
    )
    heading += (
        "\nCoverage: Selected inputs only. Open Processing for the full saved result."
    )
    # Keep the exact saved citation text. Match only the value of each metric.
    offset = len(heading) + 1
    for line in measures.splitlines():
        label, separator, value = line.rpartition(": ")
        if separator and value:
            ranges.append((offset + len(label) + len(separator), offset + len(line)))
        offset += len(line) + 1
    material = corpus.make_material(
        "report",
        run.operation,
        None,
        result,
        [corpus.dependency(kind, key) for kind, key in members],
        f"Saved analysis · {method}",
        reverse(
            "core:analysis:detail",
            args=(case.pk, run.pk),
            query={"summary": "1"} if measures else None,
            fragment="processing-summary" if measures else None,
        ),
        version=[str(result.pk), run.equivalence_key, run.status],
        suffix=heading + ("\n" + measures if measures else ""),
        value_ranges=ranges,
        gap="The saved analysis has partial coverage."
        if run.status == "partial"
        else "",
        start=start,
        size=size,
    )
    material.locator["result_id"] = str(result.pk)
    material.locator["selected_count"] = selected_count
    return material
