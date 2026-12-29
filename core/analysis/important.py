"""Validate and present exact retained findings for case Important items."""

from django.core.exceptions import ValidationError
from django.db.models import Value
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from core.analysis.address_estimates import require_current_geocode_reviews
from core.analysis.catalogue import raw_finding_item
from core.analysis.errors import AnalysisError
from core.analysis.findings import finding_row
from core.analysis.navigation import retained_finding_url
from core.analysis.passages import unavailable_passage
from core.analysis.projection import is_timing_only
from core.analysis.sightings import (
    review_outcome,
    saved_group,
    sighting_reviews,
    validate_current_sighting,
)
from core.analysis.source_resolution import SourceResolutionCache, resolve_inputs
from core.evidence.types import KIND_LABELS
from core.models import AnalysisResult
from text.analysis.attributed_sources import (
    result_batches,
    verify_saved_membership,
    writing_scope,
)


def has_available_citations(operation, finding, source_map):
    """Check canonical citations even when there is no searchable projection."""
    if (
        not isinstance(finding, dict)
        or not isinstance(finding.get("label"), str)
        or not isinstance(finding.get("text", ""), str)
        or not isinstance(finding.get("values", {}), dict)
    ):
        return False
    cited = finding.get("source_ids")
    return (
        isinstance(cited, list)
        and bool(cited)
        and all(isinstance(key, str) and key in source_map for key in cited)
        and not unavailable_passage(operation, finding, source_map)
    )


def retained_finding_target(case, result_id, index, *, check_files=True):
    """Resolve one exact saved finding for case lists and follow-ups."""
    if not 0 <= index <= 2**31 - 1:
        raise Http404
    result = get_object_or_404(
        AnalysisResult.objects.select_related("run__previous_run")
        .defer(
            "data",
            "provenance",
            "run__previous_run__inputs",
            "run__previous_run__parameters",
        )
        .annotate(item_index=Value(index), raw_item=raw_finding_item("data")),
        case=case,
        run__case=case,
        pk=result_id,
    )
    if not isinstance(result.raw_item, dict):
        raise Http404
    cache = SourceResolutionCache(
        case, active_only=True, through=timezone.now(), check_files=check_files
    )
    return finding_target(case, result, index, finding=result.raw_item, cache=cache)


def finding_target(case, result, item_index, *, finding=None, cache=None):
    """Return a row only when the requested canonical finding remains readable."""
    run = result.run
    if (
        result.case_id != case.pk
        or run.case_id != case.pk
        or (run.previous_run_id and run.previous_run.case_id != case.pk)
        or item_index < 0
        or (run.operation == "sighting_group" and item_index != 0)
    ):
        raise Http404("Finding unavailable.")
    try:
        cache = cache or SourceResolutionCache(case, active_only=True)
        if finding is None:
            finding = result.data["items"][item_index]
        if run.operation == "sighting_group":
            _, sighting, sources = saved_group(case, run, cache=cache)
        elif scope := writing_scope(run.operation, run.parameters):
            verify_saved_membership(case, scope, run.inputs, result.pk)
            sources = [
                source
                for batch in result_batches(
                    case, scope, run.inputs, {"items": [finding]}, with_content=False
                )
                for source in batch
            ]
        else:
            sources = resolve_inputs(
                run, case, require_current_review=False, cache=cache
            )
    except (
        AnalysisError,
        Http404,
        ValidationError,
        IndexError,
        KeyError,
        TypeError,
        ValueError,
    ):
        raise Http404("Finding unavailable.") from None

    source_map = {str(source.id): source for source in sources}
    if not has_available_citations(run.operation, finding, source_map):
        raise Http404("Finding unavailable.")
    row = finding_row(finding, item_index, case, run, sources=sources)
    title = row["short_value"] or row["label"]
    label = f"{row['label']} finding" if row["short_value"] else "Finding"
    qualifiers = []
    if row["ai_suggestion"]:
        qualifiers.append("AI suggestion")
    if run.status == "partial":
        qualifiers.append("Partial coverage")
    if is_timing_only(run.operation, finding):
        qualifiers.append("Timing only")
    if row["weak_plate_region"]:
        qualifiers.append("Weak plate region")
    if row["low_ocr_score"]:
        qualifiers.append("Low OCR score")
    if run.operation == "sighting_group":
        title = f"Sighting group · {sighting['anchor']['title']}"
        label = "Saved proposal"
        try:
            validate_current_sighting(run, case, sources)
        except AnalysisError:
            label = "Historical proposal"
        latest = sighting_reviews(case, result).only("decision").first()
        qualifiers.append(review_outcome(latest))
    else:
        try:
            require_current_geocode_reviews(run, sources)
        except AnalysisError as error:
            if error.code != "geocode_review_required":
                raise Http404("Finding unavailable.") from None
            qualifiers.append("Address estimate no longer selected")
    cited = list(dict.fromkeys(finding["source_ids"]))
    source = source_map[cited[0]]
    # The same value and even the same title can occur on distinct originals.
    locator = f"{KIND_LABELS[source.kind]} {str(source.item.pk)[:8]}"
    if source.attachment:
        locator += f" · Attachment {str(source.attachment.pk)[:8]}"
    if len(cited) > 1:
        locator += f" · {len(cited) - 1} more source{'s' if len(cited) > 2 else ''}"
    source_label = (
        f"From {source.item.title} · {locator}"
        f" · Result {str(result.pk)[:8]}, item {item_index + 1}"
    )
    return {
        "title": title,
        "label": label,
        "source_label": source_label,
        "link_label": f"{title} · {source_label}",
        "original_url": source.original_url,
        "qualifiers": [*qualifiers, source_label],
        "url": retained_finding_url(case.pk, run, item_index),
    }
