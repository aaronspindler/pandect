"""Read a bounded neighbourhood of an exact match in a retained original."""

from django.core.exceptions import ValidationError
from django.http import Http404
from django.urls import reverse

from cases.permissions import case_context, get_case_for_verified_user
from core.analysis.errors import AnalysisError
from core.analysis.source_resolution import SourceResolutionCache, resolve_snapshots
from core.analysis.sources import cited_text_range, original_text_range
from core.evidence.source_clocks import message_event_time, reported_message_day
from document.analysis.comparison import matching_passages
from text.analysis.claim_comparison import validate_selection
from ui.live import render_live


def needs_passage_content(operation, label=None):
    """A shared set of searchable findings can include claims, but not date details."""
    from core.evidence.time_claims import is_time_claim

    if label is None:
        return operation in {"document_comparison", "content_events"}
    return operation == "document_comparison" or is_time_claim(operation, label)


def unavailable_passage(operation, item, source_map):
    """Check exact quotations before displaying or downloading a saved finding."""
    from core.evidence.time_claims import unavailable_time_claim

    if operation == "document_comparison":
        return not matching_passages(item, source_map)
    return unavailable_time_claim(operation, item, source_map)


def with_cited_original_text(case, resolved):
    """Fetch bodies only for cited originals on this page, never every run input."""
    page = list(resolved)
    selections = {}
    for finding, run, sources, _ in page:
        if len(sources) == 1 and sources[0].has_original_text:
            selections[finding.pk] = next(
                entry for entry in reversed(run.inputs) if entry["id"] == sources[0].id
            )
    cache = SourceResolutionCache(case, active_only=True)
    cache.prepare(selections.values())
    for finding, run, sources, warning in page:
        if selection := selections.get(finding.pk):
            try:
                (original,) = resolve_snapshots([selection], case, cache=cache)
            except AnalysisError, Http404:
                sources = []
            else:
                source = sources[0]
                sources = (
                    [original]
                    if (original.item, original.attachment)
                    == (source.item, source.attachment)
                    else []
                )
        yield finding, run, sources, warning


def add_passage_link(row, finding, run, source, *, comparison):
    if not source.has_original_text:
        return
    if comparison:
        offsets = original_text_range(source, finding.raw_item, run.operation)
        if not offsets:
            return
        row["passage"] = _excerpt(source, *offsets)
    elif run.operation not in {
        "entities",
        "content_events",
        "text_topics",
        "message_leads",
        "claim_comparison",
        "copied_text",
        "session_summaries",
        "question_synthesis",
    }:
        return
    # The reader rechecks the exact item and original before highlighting a passage.
    link = row["sources"][0]
    link["passage"] = True
    link["url"] = original_passage_url(source, finding.pk)
    if source.attachment:
        link["title"] += f" · Supplied transcript {str(source.attachment.pk)[:8]}"


def original_passage_url(source, finding_id):
    query = {"cited_finding": finding_id}
    if source.attachment:
        query["audio_attachment"] = source.attachment.pk
    return reverse(
        "core:evidence:detail",
        args=[source.item.case_id, source.kind, source.item.pk],
        query=query,
        fragment="cited-passage",
    )


def _excerpt(source, start, end, *, match_limit=160):
    text = source.text
    left = max(0, start - 110)
    right = min(len(text), end + 110)
    segment_number = None
    if source.derived_result_id:
        # Do not bring in another speaker or another page as surrounding text.
        for segment in source.segments:
            if segment["start"] <= start < end <= segment["end"]:
                segment_number = segment["finding_index"] + 1
                left = max(left, segment["start"])
                right = min(right, segment["end"])
                break
        else:
            return None
    passage = {
        "before": ("…" if left else "") + text[left:start],
        "match": text[start : min(start + match_limit, end)],
        "after": ("…" if end - start > match_limit else "")
        + text[end:right]
        + ("…" if right < len(text) else ""),
        "collected": source.item.collected_at,
        "segment": segment_number,
    }
    if source.attachment:
        passage["reported"] = source.item.occurred_at
        passage["time_label"] = "Call time"
    elif source.kind == "text-message":
        passage["reported"] = message_event_time(source.item)
        passage["time_label"] = "Message time"
        if not passage["reported"]:
            passage["day"] = reported_message_day(source.item)
        if source.item.sender and source.item.sender.case_id == source.item.case_id:
            passage["sender"] = source.item.sender
    return passage


def changed_passage_response(request, case):
    """Recheck membership and the evidence revision after reading the originals."""
    current = get_case_for_verified_user(request.user.pk, case.pk)
    if current.activity.evidence == case.activity.evidence:
        return None
    return render_live(
        request,
        "core/analysis/comparison_changed.html",
        case_context(current, request.user),
        status=409,
    )


def claim_trace(items, sources, parameters):
    """Compare cited wording in one saved claim selection, without rerunning it."""
    if len(items) != len(sources):
        return None
    try:
        selected, first, last = validate_selection(sources, parameters)
    except AnalysisError, ValidationError:
        return None
    remaining = {source.id: source for source in sources}
    rows = []
    # The results list can prioritize a conflict ahead of the selected claim.
    for item in sorted(items, key=lambda item: item["index"]):
        ids = item.get("source_ids", [])
        source = remaining.pop(ids[0], None) if len(ids) == 1 else None
        if not source:
            return None
        span = cited_text_range(source, item, "claim_comparison")
        if not rows and (source != selected or span != (first, last)):
            return None
        passage = None
        if span:
            start, end = span
            passage = _excerpt(source, start, end, match_limit=end - start)
            if passage:
                passage.update(start=start, end=end)
        rows.append({"item": item, "source": source.item, "passage": passage})

    if rows[0]["item"]["label"] != "Source claim" or not rows[0]["passage"]:
        return None
    quoted = [row for row in rows if row["passage"]]
    claim = quoted[0]["passage"]["match"]
    for row in quoted[1:]:
        row["same_words"] = row["passage"]["match"] == claim
    timed = all(row["passage"].get("reported") for row in quoted)
    if timed:
        quoted.sort(key=lambda row: row["passage"]["reported"])
        rows = quoted + [row for row in rows if not row["passage"]]
    return {
        "rows": rows,
        "quoted": len(quoted),
        "ordered": timed,
        "unquoted": len(sources) - len(quoted),
        "earliest": quoted[0]["passage"]["reported"]
        if timed and len(quoted) > 1
        else None,
    }
