"""Browse current findings and their original citations without running analysis."""

from base64 import b64encode
from functools import partial

from django.core.paginator import Paginator
from django.db.models import F
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.catalogue import (
    finding_queryset,
    raw_finding_item,
    resolved_findings,
)
from core.analysis.errors import AnalysisError
from core.analysis.findings import finding_row, source_reading
from core.analysis.important import has_available_citations
from core.analysis.result_reader import citation_targets, source_excerpt
from core.analysis.source_resolution import SourceResolutionCache, resolve_snapshots
from core.evidence.types import KIND_LABELS
from core.parser_contract import valid_region
from core.parsers import MAX_BYTES, preview_slot
from core.storage import verify_file_contents
from image.previews import image_preview, marked_preview_region
from phone.analysis.presentation import addition_label

FINDINGS_PER_PAGE = 6
SOURCES_PER_FINDING = 3


def _valid_anchor(anchor):
    return (
        isinstance(anchor, dict)
        and isinstance(anchor.get("source_id"), str)
        and (
            "page" not in anchor
            or type(anchor["page"]) is int
            and 1 <= anchor["page"] <= 100
        )
        and ("region" not in anchor or valid_region(anchor["region"]))
    )


def _valid_citation(anchor, sources):
    """Check the nested anchors the reader will follow before offering the link."""
    if not _valid_anchor(anchor) or anchor["source_id"] not in sources:
        return False
    ranges = anchor.get("extraction_ranges", [])
    return isinstance(ranges, list) and all(
        isinstance(part, dict)
        and type(part.get("finding_index")) is int
        and part["finding_index"] >= 0
        and isinstance(part.get("original_anchors"), list)
        and all(_valid_anchor(original) for original in part["original_anchors"])
        for part in ranges
    )


def _cited_source(run, source, cache):
    selection = next(entry for entry in run.inputs if entry["id"] == source.id)
    (resolved,) = resolve_snapshots([selection], cache.case, cache=cache)
    return resolved


def _valid_entity(run, item, sources, cache):
    """A derived entity quotes one exact span of one retained extraction."""
    if run.operation != "entities" or not any(s.derived_result_id for s in sources):
        return True
    anchors = item.get("anchors", [])
    if len(sources) != 1 or len(anchors) != 1:
        return False
    anchor = anchors[0]
    start, end = anchor.get("start"), anchor.get("end")
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        return False
    try:
        source = _cited_source(run, sources[0], cache)
    except AnalysisError, AttributeError, KeyError, TypeError, ValueError:
        return False
    return (
        end <= len(source.text)
        and source.text[start:end] == item.get("text")
        and anchor == source.anchor(start=start, end=end)
    )


def _citation_url(case, page, finding, source):
    return reverse(
        "core:analysis:graph",
        args=[case.pk],
        query={"page": page.number, "finding": finding.pk, "source": source.id},
        fragment="citation",
    )


def _reader(case, actor, finding, run, sources, source, cache):
    """Read only the selected original. Keep its citation if storage is unavailable."""
    raw = finding.raw_item
    row = source_reading(raw, finding.item_index, run, case, sources, source)
    record = source.attachment or source.item
    row["checksum"] = record.sha256
    row["audio_checksum"] = getattr(record, "audio_sha256", "")
    try:
        has_original_text = source.has_original_text
        if has_original_text or source.attachment:
            source = _cited_source(run, source, cache)
        if has_original_text:
            row["excerpt"] = source_excerpt(source, row["anchors"])
        target, original, anchors, _, _ = citation_targets(
            raw | {"index": finding.item_index},
            source,
            row["anchors"],
            operation=run.operation,
            result_id=finding.result_id,
            focused_id=finding.pk,
            focused=True,
        )
        if getattr(record, "file", None) and record.byte_size > MAX_BYTES:
            row["oversized"] = MAX_BYTES
        elif source.kind == "image":
            regions = [a for a in anchors if a.get("region")]
            space = regions[0].get("coordinate_space") if len(regions) == 1 else None
            jpeg = image_preview(
                source.item,
                actor_id=actor.pk,
                orient=space != "original_unoriented_pixels",
            )
            row["image"] = "data:image/jpeg;base64," + b64encode(jpeg).decode("ascii")
            if space in ("original_unoriented_pixels", "oriented_image"):
                row["marked_preview"] = marked_preview_region(
                    row["image"], regions[0]["region"]
                )
        elif getattr(record, "file", None):
            with preview_slot(actor.pk, case.pk):
                verify_file_contents(
                    record,
                    case.pk,
                    checksum=row["audio_checksum"] or record.sha256,
                )
    except (AnalysisError, OSError, ValueError) as error:
        if getattr(error, "code", "") in {
            "unsupported_image_format",
            "image_pixel_limit",
            "prepared_image_limit",
        }:
            row["unsupported"] = True
        else:
            row["unavailable"] = True
            return row
    row.update(source_url=target, anchors=anchors)
    if source.derived_result_id:
        row["original_url"] = original
    return row


@product_login_required
@require_safe
def investigation_graph(request, case_id):
    case = get_case(request.user, case_id)
    findings = (
        finding_queryset(case, {}, case_wide_latest=True)
        .exclude(result__run__operation="narrative_relationships")
        .annotate(run_id=F("result__run_id"), raw_item=raw_finding_item())
        .only("id", "result_id", "item_index", "label")
    )
    page = Paginator(findings, FINDINGS_PER_PAGE).get_page(request.GET.get("page"))
    selected = request.GET.get("finding")
    citation = request.GET.get("source")
    groups = {}
    reader = None
    unavailable = 0
    cache = SourceResolutionCache(case, active_only=True, check_files=False)
    for finding, run, sources, warning in resolved_findings(
        case, page, references_only=True
    ):
        raw = finding.raw_item
        by_id = {source.id: source for source in sources}
        if (
            not has_available_citations(run.operation, raw, by_id)
            or raw["label"] != finding.label
            or set(raw["source_ids"]) != by_id.keys()
            or not isinstance(raw.get("anchors", []), list)
            or not all(_valid_citation(a, by_id) for a in raw.get("anchors", []))
            or not _valid_entity(run, raw, sources, cache)
        ):
            unavailable += 1
            continue
        row = finding_row(raw, finding.item_index, case, run, sources=sources)
        active = str(finding.pk) == selected
        if active and citation not in by_id:
            raise Http404
        position = sources.index(by_id[citation]) if active else 0
        start = position // SOURCES_PER_FINDING * SOURCES_PER_FINDING
        stop = min(start + SOURCES_PER_FINDING, len(sources))

        link = partial(_citation_url, case, page, finding)
        for index in range(start, stop):
            source = sources[index]
            group = groups.setdefault(
                (source.item, source.attachment),
                {
                    "title": source.item.title,
                    "kind": KIND_LABELS[source.kind],
                    "attachment": addition_label(source, run.operation),
                    "edges": [],
                },
            )
            current = active and index == position
            edge = {
                "row": row,
                "id": f"citation-{finding.pk}-{source.id}",
                "url": link(source),
                "active": active,
                "current": current,
                "number": index + 1,
                "total": len(sources),
            }
            group["edges"].append(edge)
            if active:
                group["neighbor"] = True
            if current:
                reader = _reader(
                    case, request.user, finding, run, sources, source, cache
                )
                reader.update(
                    edge=edge,
                    warning=warning,
                    previous=link(sources[index - 1]) if index else None,
                    next=link(sources[index + 1]) if index + 1 < len(sources) else None,
                    retry_url=edge["url"].partition("#")[0],
                )
    if reader is None and (selected is not None or citation is not None):
        raise Http404
    return render(
        request,
        "core/analysis/graph.html",
        case_context(case, request.user)
        | {
            "nav_section": "connections",
            "groups": groups.values(),
            "reader": reader,
            "page": page,
            "unavailable": unavailable,
            "pages_query": {},
            "origin": reader["retry_url"] + "#" + reader["edge"]["id"]
            if reader
            else "",
        },
    )
