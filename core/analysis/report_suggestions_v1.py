"""Versioned publication of model suggestions retained only in analysis reports.

Used by new analysis, upgrades and offline imports. Preserve previously published
row IDs and citation text. Never send the saved input manifest as search text.
"""

from itertools import batched
from uuid import UUID

from django.db import transaction
from django.db.models import F, Q

from core.analysis.catalogue_policy_v1 import is_result_detail, is_run_detail
from core.analysis.projection import finding_values, is_ai_suggestion

STATUS_OPERATIONS = (
    "narrative_relationships",
    "content_events",
    "message_leads",
    "session_summaries",
    "text_topics",
    "conversation_link",
)
OPERATIONS = (*STATUS_OPERATIONS, "question_synthesis", "claim_comparison")


def search_details_query():
    """Match AI rows only, including mixed legacy keyword and topic reports."""
    return (
        Q(catalogue_visibility="report_detail")
        & ~Q(result__run__parameters__contains={"_search_generation": "briefs"})
        & (
            Q(
                result__run__operation__in=STATUS_OPERATIONS,
                search_item__values__has_key="status",
            )
            | Q(
                result__run__operation="question_synthesis",
                search_item__values__has_key="section",
            )
            | Q(
                result__run__operation="claim_comparison",
                search_item__values__Interpretation="AI suggestion",
            )
        )
    )


def suggestion_values(item):
    """Only investigator-visible values. Omit chunk IDs, prompts and internal data."""
    return {
        key: value
        for key in (
            "status",
            "target",
            "scope",
            "section",
            "subject",
            "object",
            "predicate",
            "qualification",
            "category",
            "Interpretation",
            "Reason",
            "inferred_session",
        )
        if type(value := item["values"].get(key)) in (str, int, float)
        and not (
            key == "Reason"
            and value == "No relevant passage was identified in this source."
        )
    }


def publish_rows(apps, result, items, inputs, *, details=False):
    """Insert each projection with its distinct cited originals in bounded batches."""
    using = result._state.db
    Finding = apps.get_model("core", "AnalysisFinding")
    Source = apps.get_model("core", "AnalysisFindingSource")
    published = False
    for chunk in batched(items, 500, strict=False):
        findings = [
            Finding(
                case_id=result.case_id,
                result_id=result.pk,
                item_index=index,
                catalogue_visibility="report_detail" if details else "finding",
                **finding_values(result.run.operation, item, inputs=inputs),
            )
            for index, item in chunk
        ]
        Finding.objects.using(using).bulk_create(findings, batch_size=500)
        references = (
            Source(
                case_id=result.case_id,
                finding_id=finding.pk,
                source_id=key,
                kind=inputs[key]["kind"],
                evidence_id=inputs[key]["evidence_id"],
                attachment_id=inputs[key].get("attachment_id"),
                source_sha256=inputs[key]["sha256"],
            )
            for finding, (_, item) in zip(findings, chunk, strict=True)
            for key in dict.fromkeys(item.get("source_ids", []))
            if key in inputs
        )
        for source_chunk in batched(references, 500, strict=False):
            Source.objects.using(using).bulk_create(source_chunk, batch_size=500)
        published = True
    return published


def _valid_source(source):
    try:
        UUID(source["id"])
        UUID(source["evidence_id"])
        if source.get("attachment_id"):
            UUID(source["attachment_id"])
        return bool(source["kind"] and source["sha256"])
    except AttributeError, KeyError, TypeError, ValueError:
        return False


def eligible_detail(operation, item, inputs):
    """Use the same citation checks when publishing and reading legacy projections."""
    if (
        not isinstance(item, dict)
        or not isinstance(item.get("label"), str)
        or not isinstance(item.get("text", ""), str)
        or not isinstance(item.get("values"), dict)
        or not is_ai_suggestion(operation, item)
        or not (is_result_detail(operation, item) or is_run_detail(operation, item))
    ):
        return False
    keys = item.get("source_ids", [])
    if not isinstance(keys, list) or any(
        not isinstance(key, str) or key not in inputs for key in keys
    ):
        return False
    anchors = item.get("anchors", [])
    cited = set(keys)
    return isinstance(anchors, list) and all(
        isinstance(anchor, dict)
        and isinstance(anchor.get("source_id"), str)
        and anchor["source_id"] in cited
        for anchor in anchors
    )


def publish_details(apps, result, *, imported=False):
    """Add missing details only. Imports reset the visibility of serialized rows."""
    if (
        result.run.operation not in OPERATIONS
        or result.run.parameters.get("_search_generation") == "briefs"
    ):
        return
    inputs = {s["id"]: s for s in result.run.inputs if _valid_source(s)}
    rows = (
        apps.get_model("core", "AnalysisFinding")
        .objects.using(result._state.db)
        .filter(case_id=result.case_id, result_id=result.pk)
    )
    existing = set(rows.values_list("item_index", flat=True))

    def missing():
        restored = []
        for index, item in enumerate(result.data.get("items", [])):
            if not eligible_detail(result.run.operation, item, inputs):
                continue
            if index not in existing:
                yield index, {**item, "values": suggestion_values(item)}
            elif imported:
                restored.append(index)
        for group in batched(restored, 500, strict=False):
            rows.filter(item_index__in=group).update(
                catalogue_visibility="report_detail"
            )

    publish_rows(apps, result, missing(), inputs, details=True)


def backfill_reports(apps, *, using, imported_case_id=None):
    results = (
        apps.get_model("core", "AnalysisResult")
        .objects.using(using)
        .filter(case_id=F("run__case_id"), run__operation__in=OPERATIONS)
    )
    if imported_case_id is not None:
        results = results.filter(case_id=imported_case_id)
    results = (
        results.select_related("run")
        .only("case_id", "data", "run__operation", "run__inputs", "run__parameters")
        .order_by("pk")
    )
    for result in results.iterator(chunk_size=2):
        with transaction.atomic(using=using):
            publish_details(apps, result, imported=imported_case_id is not None)
