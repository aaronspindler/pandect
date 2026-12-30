"""Browse current findings and their original citations without running analysis."""

from base64 import b64encode
from collections import Counter, defaultdict
from contextlib import closing
from functools import partial
from itertools import batched
from uuid import UUID

from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_safe

from cases.permissions import case_context
from config.access import product_login_required
from core.analysis import graph_live
from core.analysis.catalogue import (
    resolved_findings,
)
from core.analysis.errors import AnalysisError
from core.analysis.findings import finding_row, source_reading
from core.analysis.graph_groups import (
    MAX_GRAPH_ITEMS,
    SECTIONS,
    bounded_graph,
    group_page,
)
from core.analysis.graph_leads import (
    NARRATIVE,
    graph_findings,
    page_relationships,
    valid_relationship,
)
from core.analysis.important import has_available_citations
from core.analysis.navigation import finding_url
from core.analysis.passages import needs_passage_content
from core.analysis.projection import is_ai_suggestion
from core.analysis.result_reader import citation_targets, source_excerpt
from core.analysis.source_resolution import SourceResolutionCache, resolve_snapshots
from core.analysis.sources import cited_text_range
from core.evidence.citation_navigation import citation_link, citation_navigation_context
from core.evidence.time_claims import claim_citations
from core.evidence.types import KIND_LABELS, LOCATION_KINDS
from core.models import AnalysisFindingSource
from core.parser_contract import valid_region
from core.parsers import MAX_BYTES, preview_slot
from core.storage import verify_file_contents
from image.previews import image_preview, marked_preview_region
from phone.analysis.message_leads import MAX_QUOTE_LENGTH, MAX_QUOTES
from phone.analysis.presentation import addition_label

FINDINGS_PER_PAGE = 6
SOURCES_PER_FINDING = 3
MAX_CHOSEN = 24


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


def _cited_sources(run, ids, cache):
    selections = [entry for entry in run.inputs if entry["id"] in ids]
    return resolve_snapshots(selections, cache.case, cache=cache)


def _valid_sighting_locations(anchors, sources):
    """Every cited observation pins its whole source, including any import row."""
    locations = {key: s for key, s in sources.items() if s.kind in LOCATION_KINDS}
    for anchor in anchors:
        key = anchor["source_id"]
        if sources[key].kind not in LOCATION_KINDS:
            continue
        source = locations.pop(key, None)
        if source is None:
            return False
        row = getattr(source.item, "source_row", None)
        if row and type(anchor.get("source_row")) is not int:
            return False
        expected = source.anchor(source_row=row) if row else source.anchor()
        if anchor != expected:
            return False
    return not locations


def _valid_passages(run, item, sources, cache, relationship):
    """Replay exact passages without treating a summary as a quotation."""
    if run.operation == NARRATIVE:
        if not relationship or len(sources) != 1:
            return False
        try:
            (source,) = _cited_sources(run, set(sources), cache)
            return valid_relationship(cache.case, relationship, item, source)
        except AnalysisError, AttributeError, KeyError, TypeError, ValueError:
            return False
    if needs_passage_content(run.operation, item["label"]):
        # The catalogue already verified temporal claims and document comparisons.
        return True
    if run.operation == "content_events":
        return bool(claim_citations(run.operation, item, sources))
    anchors = item.get("anchors", [])
    if run.operation == "sighting_group":
        return _valid_sighting_locations(anchors, sources)

    lead = run.operation == "message_leads"
    quoted = run.operation in {"entities", "claim_comparison"}
    if lead:
        if (
            not 1 <= len(anchors) == len(sources) <= MAX_QUOTES
            or [a["source_id"] for a in anchors] != item["source_ids"]
            or any(
                s.kind != "text-message" or not s.has_original_text
                for s in sources.values()
            )
        ):
            return False
    elif quoted:
        # Older findings can link the original without quoting a passage.
        if len(sources) != 1 or not anchors:
            return not any(s.derived_result_id for s in sources.values()) and not any(
                "start" in a or "end" in a for a in anchors
            )
        (source,) = sources.values()
        if not source.derived_result_id and (
            not source.has_original_text or anchors == [source.anchor()]
        ):
            return True
        if len(anchors) != 1:
            return False
    else:
        # A whole-source citation, e.g. a location estimate, has no text range.
        anchors = [
            a
            for a in anchors
            if (
                sources[a["source_id"]].derived_result_id
                and a != sources[a["source_id"]].anchor()
            )
            or (
                sources[a["source_id"]].has_original_text
                and ("start" in a or "end" in a)
            )
        ]
        if not anchors:
            return True

    try:
        resolved = _cited_sources(run, {a["source_id"] for a in anchors}, cache)
    except AnalysisError, AttributeError, KeyError, TypeError, ValueError:
        return False
    if quoted:
        return cited_text_range(resolved[0], item, run.operation) is not None
    by_id = {s.id: s for s in resolved}
    if lead:
        citations = claim_citations(run.operation, item, by_id)
        return bool(
            citations
            and citations[0][1] == item.get("text")
            and all(len(quote) <= MAX_QUOTE_LENGTH for _, quote in citations)
        )
    for anchor in anchors:
        source = by_id[anchor["source_id"]]
        start, end = anchor.get("start"), anchor.get("end")
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= len(source.text)
            or source.derived_result_id
            and anchor != source.anchor(start=start, end=end)
        ):
            return False
    return True


def _citation_url(case, page, finding, source, *, show_leads, origin, label):
    query = {"page": page.number} if page else {"view": "citation"}
    url = reverse(
        "core:analysis:graph",
        args=[case.pk],
        query=query
        | _lead_query(show_leads)
        | {"finding": finding.pk, "source": source.id},
        fragment="citation",
    )
    return citation_link(url, origin, case.pk, label)


def _passage_links(source, anchors):
    """Each verified extraction row or original span keeps its own destination."""
    for anchor in anchors:
        if source.derived_run_id:
            for part in anchor.get("extraction_ranges", []):
                index = part["finding_index"]
                label = f"Extraction row {index + 1}"
                if part["end"] > part["start"]:
                    label += f" · characters {part['start'] + 1}–{part['end']}"
                yield (
                    label,
                    finding_url(source.item.case_id, source.derived_run_id, index),
                )
        elif source.has_original_text and "start" in anchor and "end" in anchor:
            start, end = anchor["start"], anchor["end"]
            query = {"passage": f"{start}-{end}"}
            if source.attachment:
                query["audio_attachment"] = source.attachment.pk
            yield (
                f"Characters {start + 1}–{end}",
                reverse(
                    "core:evidence:detail",
                    args=[source.item.case_id, source.kind, source.item.pk],
                    query=query,
                    fragment="cited-passage",
                ),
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
        if (has_original_text or source.attachment) and not needs_passage_content(
            run.operation
        ):
            (source,) = _cited_sources(run, {source.id}, cache)
        if has_original_text:
            row["excerpt"] = source_excerpt(source, row["anchors"])
        target, original, anchors, _, intervals = citation_targets(
            raw | {"index": finding.item_index},
            source,
            row["anchors"],
            operation=run.operation,
            result_id=finding.result_id,
            focused_id=finding.pk,
            focused=True,
        )
        links = list(_passage_links(source, row["anchors"]))
        if len(links) == 1 and len(sources) > 1 and has_original_text:
            target = links[0][1]
        if len(intervals) > 1:
            links.extend(
                (f"{cue['start']}–{cue['end']} seconds", cue["url"])
                for cue in intervals
            )
        if len(links) > 1:
            row["passages"] = links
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


def _lead_query(show_leads):
    return {"leads": "1"} if show_leads else {}


def _checked_citations(case, findings, cache, show_leads=False):
    resolved = list(resolved_findings(case, findings, references_only=True))
    relationships = page_relationships(case, resolved, show_leads)
    for finding, run, sources, warning in resolved:
        raw = finding.raw_item
        finding.relationship = relationships.get(finding.pk)
        by_id = {source.id: source for source in sources}
        if (
            not has_available_citations(run.operation, raw, by_id)
            or raw["label"] != finding.label
            or set(raw["source_ids"]) != by_id.keys()
            or not isinstance(raw.get("anchors", []), list)
            or not all(_valid_citation(a, by_id) for a in raw.get("anchors", []))
            or not _valid_passages(run, raw, by_id, cache, finding.relationship)
        ):
            by_id = {}
        yield finding, run, sources, warning, by_id


def case_citations(case, *, show_leads=False):
    """Check the size before resolving sources. Keep one route per original."""
    findings = graph_findings(case, show_leads)
    if findings[MAX_GRAPH_ITEMS:].exists():
        raise AnalysisError("graph_budget_exhausted")
    citations = defaultdict(dict)
    count = 0
    position = 0
    candidates = findings[: MAX_GRAPH_ITEMS + 1].iterator(chunk_size=48)
    with closing(candidates):
        for batch in batched(candidates, 48, strict=False):
            if position + len(batch) > MAX_GRAPH_ITEMS:
                raise AnalysisError("graph_budget_exhausted")
            cache = SourceResolutionCache(case, active_only=True, check_files=False)
            for finding, run, _, _, by_id in _checked_citations(
                case, batch, cache, show_leads
            ):
                for source in by_id.values():
                    originals = citations[source.kind]
                    key = source.item.pk
                    estimate = source.derived_coordinates is not None
                    if key in originals:
                        if not estimate or originals[key]["estimate"]:
                            continue
                    else:
                        count += 1
                        if count > MAX_GRAPH_ITEMS:
                            raise AnalysisError("graph_budget_exhausted")
                    originals[key] = {
                        "estimate": estimate,
                        "suggestion": is_ai_suggestion(run.operation, finding.raw_item),
                        "relationship": finding.relationship,
                        "route": {
                            **_lead_query(show_leads),
                            "page": position // FINDINGS_PER_PAGE + 1,
                            "finding": finding.pk,
                            "source": source.id,
                        },
                    }
                position += 1
    return citations


def _finding_id(value):
    try:
        return UUID(value)
    except ValueError:
        raise Http404 from None


def _shared_originals(request, case):
    show_leads = request.GET.get("leads") == "1"
    chosen = set(map(_finding_id, request.GET.getlist("chosen")))
    comparing = request.GET.get("compare") == "1"
    context = case_context(case, request.user) | {
        "nav_section": "connections",
        "view": "shared",
        "limit": MAX_CHOSEN,
        "chosen": sorted(chosen),
        "revise": _finding_id(v) if (v := request.GET.get("revise")) else None,
    }
    template = "core/analysis/graph_shared.html"
    if len(chosen) > MAX_CHOSEN:
        return render(request, template, context | {"oversized": True}, status=400)
    findings = graph_findings(case, show_leads)
    selected = findings.filter(pk__in=chosen)
    cache = SourceResolutionCache(case, active_only=True, check_files=False)
    number = request.GET.get("page")
    if not comparing or len(chosen) < 2:
        if selected.count() != len(chosen):
            raise Http404
        page = Paginator(findings, FINDINGS_PER_PAGE).get_page(number)
        rows = []
        for finding, run, sources, warning, by_id in _checked_citations(
            case, page, cache, show_leads
        ):
            if not by_id and finding.pk in chosen:
                return render(request, template, context | {"stale": True})
            if by_id:
                row = finding_row(
                    finding.raw_item, finding.item_index, case, run, sources=sources
                )
                rows.append(
                    row
                    | {
                        "pk": finding.pk,
                        "relationship": finding.relationship,
                        "run_id": finding.run_id,
                        "title": sources[0].item.title,
                        "warning": warning,
                    }
                )
        return render(
            request,
            template,
            context
            | {
                "page": page,
                "rows": rows,
                "too_few": comparing,
                "other_pages": sorted(chosen - {f.pk for f in page}),
                "unavailable": len(page) - len(rows),
            },
        )

    # The full selection decides overlap and possible copies before any page
    # or per-finding source limit. Keep multiple anchors on the same acquisition.
    selected = list(selected)
    if len(selected) != len(chosen):
        raise Http404
    links = AnalysisFindingSource.objects.filter(case=case, finding__in=selected)
    if links[MAX_GRAPH_ITEMS:].exists():
        raise AnalysisError("graph_budget_exhausted")
    groups = {}
    digests = Counter()
    for finding, run, sources, warning, by_id in _checked_citations(
        case, selected, cache, show_leads
    ):
        if not by_id:
            return render(request, template, context | {"stale": True})
        row = finding_row(
            finding.raw_item, finding.item_index, case, run, sources=sources
        )
        for index, source in enumerate(sources, 1):
            record = source.attachment or source.item
            key = (source.kind, source.item.pk, getattr(source.attachment, "pk", None))
            if key not in groups:
                digest = getattr(record, "audio_sha256", "") or record.sha256
                digests[digest] += 1
                groups[key] = {
                    "pk": record.pk,
                    "title": source.item.title,
                    "kind": KIND_LABELS[source.kind],
                    "attachment": addition_label(source, run.operation),
                    "digest": digest,
                    "findings": set(),
                    "edges": [],
                }
            group = groups[key]
            group["findings"].add(finding.pk)
            group["edges"].append(
                {
                    "id": f"citation-{finding.pk}-{source.id}",
                    "row": row,
                    "finding": finding,
                    "source": source,
                    "number": index,
                    "total": len(sources),
                    "warning": warning,
                }
            )
    for group in groups.values():
        group["count"] = len(group["findings"])
        group["copies"] = digests[group["digest"]] if group["digest"] else 0
    ordered = sorted(groups.values(), key=lambda g: -g["count"])
    page = Paginator(ordered, FINDINGS_PER_PAGE).get_page(number)
    query = {"view": "shared", "chosen": sorted(chosen), "compare": "1"} | _lead_query(
        show_leads
    )
    if request.GET.get("accepted") == "1":
        query["accepted"] = "1"
    if context["revise"]:
        query["revise"] = context["revise"]
    origin = reverse(
        "core:analysis:graph", args=[case.pk], query=query | {"page": page.number}
    )
    for group in page:
        for edge in group["edges"]:
            edge["url"] = _citation_url(
                case,
                None,
                edge["finding"],
                edge["source"],
                show_leads=show_leads,
                origin=origin + "#" + edge["id"],
                label="Back to shared originals",
            )
    return render(
        request,
        template,
        context
        | {
            "groups": page,
            "query": query,
            "total": len(groups),
            "shared": sum(g["count"] > 1 for g in ordered),
        },
    )


@product_login_required
@require_safe
def investigation_graph(request, case_id):
    return graph_live.render(request, case_id, _graph_page)


def _graph_page(request, case):
    show_leads = request.GET.get("leads") == "1"
    view = request.GET.get("view")
    if view in ("groups", "list"):
        section = request.GET.get("section", "conversations")
        if section not in SECTIONS:
            raise Http404
        return bounded_graph(
            request,
            case,
            partial(group_page, section=section, get_citations=case_citations),
        )
    if view == "shared":
        return bounded_graph(request, case, _shared_originals)
    selected = request.GET.get("finding")
    citation = request.GET.get("source")
    navigation = citation_navigation_context(request)
    origin = navigation.get("citation_back_url", "")
    findings = graph_findings(case, show_leads)
    if view == "citation":
        findings = findings.filter(pk=_finding_id(selected or ""))
    number = graph_live.finding_page_number(
        request, findings, selected, FINDINGS_PER_PAGE
    )
    page = Paginator(findings, FINDINGS_PER_PAGE).get_page(number)
    groups = {}
    reader = None
    unavailable = 0
    cache = SourceResolutionCache(case, active_only=True, check_files=False)
    for finding, run, sources, warning, by_id in _checked_citations(
        case, page, cache, show_leads
    ):
        raw = finding.raw_item
        if not by_id:
            unavailable += 1
            continue
        row = finding_row(raw, finding.item_index, case, run, sources=sources)
        active = str(finding.pk) == selected
        if active and citation not in by_id:
            raise Http404
        position = sources.index(by_id[citation]) if active else 0
        start = position // SOURCES_PER_FINDING * SOURCES_PER_FINDING
        stop = min(start + SOURCES_PER_FINDING, len(sources))

        link = partial(
            _citation_url,
            case,
            None if view == "citation" else page,
            finding,
            show_leads=show_leads,
            origin=origin,
            label=navigation.get("citation_back_label", ""),
        )
        for index in range(start, stop):
            source = sources[index]
            group = groups.setdefault(
                (source.item, source.attachment),
                {
                    "title": source.item.title,
                    "record_id": (source.attachment or source.item).pk,
                    "kind": KIND_LABELS[source.kind],
                    "source_kind": source.kind,
                    "attachment": addition_label(source, run.operation),
                    "edges": [],
                },
            )
            current = active and index == position
            edge = {
                "row": row,
                "relationship": finding.relationship,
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
                if relationship := finding.relationship:
                    reader["relationship_url"] = reverse(
                        "core:analysis:relationships",
                        args=[case.pk],
                        query={"lead": relationship.pk},
                        fragment=f"relationship-{relationship.pk}",
                    )
                    reader["graph_url"] = reverse(
                        "core:analysis:graph",
                        args=[case.pk],
                        query=_lead_query(show_leads) | {"page": page.number},
                    )
                retry = edge["url"].partition("#")[0]
                if passages := reader.get("passages"):
                    reader["passages"] = Paginator(
                        passages, FINDINGS_PER_PAGE
                    ).get_page(request.GET.get("passage_page"))
                    retry += f"&passage_page={reader['passages'].number}"
                reader.update(
                    edge=edge,
                    # Closing shows only the first group of sources for each finding.
                    close_id=f"citation-{finding.pk}-{sources[0].id}"
                    if start
                    else edge["id"],
                    warning=warning,
                    previous=link(sources[index - 1]) if index else None,
                    next=link(sources[index + 1]) if index + 1 < len(sources) else None,
                    retry_url=retry,
                )
    if reader is None and (selected is not None or citation is not None):
        raise Http404
    return render(
        graph_live.at_page(request, page),
        "core/analysis/graph.html",
        case_context(case, request.user)
        | navigation
        | {
            "nav_section": "connections",
            "shared_return": origin if view == "citation" else "",
            "groups": groups.values(),
            "reader": reader,
            "page": page,
            "unavailable": unavailable,
            "pages_query": _lead_query(show_leads)
            | ({"source_return": request.GET["source_return"]} if navigation else {}),
            "origin": reader["retry_url"] + "#" + reader["edge"]["id"]
            if reader
            else "",
        },
    )
