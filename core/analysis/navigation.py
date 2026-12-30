"""Finding pages and source links share one zero-based index convention."""

from enum import StrEnum
from functools import partial
from urllib.parse import parse_qsl, urlencode
from uuid import UUID

from django.urls import reverse

from audio.navigation import audio_reader_params
from core.evidence.citation_navigation import citation_link
from core.evidence.navigation import collection_params
from core.evidence.queries import scoped_evidence
from core.evidence.types import KIND_LABELS
from core.important.navigation import return_params
from core.models import AnalysisRun

FINDINGS_PER_PAGE = 50
FINDINGS_LIST_FIELDS = (
    "q",
    "method",
    "kind",
    "evidence",
    "person",
    "history",
    "sort",
    "weak",
    "page",
)


class ProcessingPage(StrEnum):
    """Public pager parameters used by Processing and its return links."""

    ACTIVE_CHECKS = "active_page"
    RUNNING_CHECKS = "running_page"
    ACTIVE_DAILY = "active_daily_page"
    RUNNING_DAILY = "running_daily_page"
    ACTIVE_IMPORTS = "active_imports_page"
    RUNNING_IMPORTS = "running_imports_page"
    PENDING_CALLS = "pending_call_imports_page"
    RUNNING_CALLS = "running_call_imports_page"
    ACTIVE_TRIPS = "active_trips_page"
    RUNNING_TRIPS = "running_trips_page"
    QUEUED_SCANS = "queued_sherlock_page"
    RUNNING_SCANS = "running_sherlock_page"
    CHAT_FAILURES = "chat_failures_page"
    SCANS = "sherlock_page"
    ADDRESS_REVIEWS = "address_reviews_page"
    ADDRESS_FAILURES = "address_failures_page"
    PREPARING = "preparing_page"
    BATCHES = "batches_page"
    IMPORTS = "imports_page"
    CALL_IMPORTS = "call_imports_page"
    CALL_REVIEWS = "call_reviews_page"
    DAILY = "daily_page"
    TRIPS = "trips_page"
    CHECKS = "page"


def history_filters(query):
    return {
        key: query[key]
        for key, choices in (
            ("kind", KIND_LABELS),
            ("status", AnalysisRun.Status.values),
        )
        if query.get(key) in choices
    }


def history_query(query):
    params = history_filters(query)
    if query.get("reviews") == "messages":
        params["reviews"] = "messages"
    if query.get("history") == "1":
        params["history"] = "1"
    if query.get("outcome") in ("completed", "failed"):
        params["outcome"] = query["outcome"]
    page = query.get("history_page", "")
    if page.isascii() and page.isdecimal() and len(page) <= 9 and int(page) > 1:
        params["history_page"] = page
    batch = query.get("batch", "")
    if len(batch) == 36:
        try:
            params["batch"] = str(UUID(batch))
        except ValueError:
            pass
    return params


def processing_back_query(history, *, batch_id=None):
    """Restore a validated detail query to the Processing list."""
    params = history.copy()
    page = params.pop("history_page", None)
    if page:
        params["page"] = page
    if params.get("batch") != str(batch_id):
        params.pop("batch", None)
    return params


def query_suffix(params):
    return "?" + urlencode(params) if params else ""


def findings_list_query(query):
    """Restore a catalogue selection through its case-bound route."""
    encoded = query.get("return_findings")
    if encoded is None or len(encoded) > 3000:
        return None
    try:
        values = dict(parse_qsl(encoded, max_num_fields=len(FINDINGS_LIST_FIELDS)))
    except ValueError:
        return None
    return {key: values[key] for key in FINDINGS_LIST_FIELDS if key in values}


def current_comparison_origin(case, chooser_query, result_query):
    """Recover the collection when a signed draft's original reader disappears."""
    source = chooser_query.get("source")
    if not source:
        return chooser_query, result_query
    kind, evidence_id = source.split(":", 2)[:2]
    if scoped_evidence(case, kind).filter(pk=evidence_id).exists():
        return chooser_query, result_query
    filters = chooser_query.get("return_collection", "")
    return {"return_collection": filters}, {
        "return_evidence": f"reader=list&{filters}" if filters else "reader=list"
    }


def evidence_return_url(case_id, query):
    """Restore an Evidence view through its case-bound route."""
    encoded = query.get("return_evidence", "")
    if not encoded or len(encoded) > 3000:
        return ""
    try:
        selection = dict(parse_qsl(encoded, max_num_fields=16))
        if selection.get("reader") == "list":
            return reverse(
                "core:evidence:list",
                args=[case_id],
                query=collection_params(selection),
            )
        evidence_id = UUID(selection["evidence"])
        kind = selection["kind"]
        if kind == "image" and "comparison" in selection:
            anchor = f"image-comparison-{UUID(selection['comparison'])}"
        elif "row" in selection:
            anchor = f"evidence-finding-{UUID(selection['row'])}"
        elif selection.get("layout") == "1":
            anchor = "evidence-layout"
        elif selection.get("reader") == "1":
            anchor = "evidence-reader"
        else:
            anchor = "evidence-history-heading"
    except KeyError, ValueError:
        return ""
    if kind not in KIND_LABELS:
        return ""
    params = collection_params(selection)
    params.update(audio_reader_params(selection))
    for key in ("findings_page", "results_page", "comparison_page"):
        if key in selection:
            params[key] = selection[key]
    return reverse(
        "core:evidence:detail",
        args=[case_id, kind, evidence_id],
        query=params,
        fragment=anchor,
    )


def evidence_return_label(url):
    if "#image-comparison-" in url:
        return "Back to saved comparisons"
    return "Back to evidence"


def result_navigation(query, case_id):
    params = history_query(query) | return_params(query)
    catalogue = findings_list_query(query)
    if catalogue is not None:
        params["return_findings"] = urlencode(catalogue)
    if evidence_return_url(case_id, query):
        params["return_evidence"] = query["return_evidence"]
    return params


def run_url(case_id, run_id, *, query=None, fragment=None):
    return reverse(
        "core:analysis:detail", args=[case_id, run_id], query=query, fragment=fragment
    )


def finding_url(case_id, run_id, finding_index, *, show_weak=False, history=None):
    params = {"weak": 1} if show_weak else {}
    params.update(
        page=finding_index // FINDINGS_PER_PAGE + 1, finding=finding_index + 1
    )
    params.update(history or {})
    return run_url(
        case_id, run_id, query=params, fragment=f"finding-{finding_index + 1}"
    )


def retained_finding_url(case_id, run, item_index, *, history=None, show_weak=False):
    if run.operation == "sighting_group":
        return reverse(
            "core:analysis:sighting_detail", args=[case_id, run.pk], query=history
        )
    if run.operation in {"imessage_import", "screenshot_messages"}:
        history = (history or {}) | {"processing": "1"}
    return finding_url(
        case_id, run.pk, item_index, history=history, show_weak=show_weak
    )


def add_finding_returns(rows, path, case_id, *, detail_label=""):
    """Keep the originating row for sources and, outside the catalogue, details."""
    for row in rows:
        back = partial(
            citation_link,
            origin=f"{path}#finding-{row['id']}",
            case_id=case_id,
            label=detail_label or "Back to findings",
        )
        # Catalogue detail links already carry the validated return_findings query.
        if detail_label:
            row["url"] = back(row["url"])
            if row.get("cited_evidence_url"):
                row["cited_evidence_url"] = back(row["cited_evidence_url"])
        if row["sources"]:
            source = row["sources"][0]
            source["url"] = back(source["url"])
        if link := row.get("context_link"):
            row["context_link"] = (back(link[0]), link[1])


def citation_context_links(case, sources):
    """Find the case tool that can show each exact citation in context."""
    from geo.trip_processing import observation_trip_urls
    from phone.conversations import conversation_url

    trips = observation_trip_urls(
        case, (source.item for source in sources if source.kind == "vehicle-location")
    )
    links = {}
    for source in sources:
        item = source.item
        if source.kind == "text-message" and item.recipient_id and not item.is_archived:
            links[str(source.id)] = (
                conversation_url(case, item),
                "View in conversation",
            )
        elif source.kind == "vehicle-location" and item.pk in trips:
            links[str(source.id)] = (trips[item.pk], "View trip")
    return links
