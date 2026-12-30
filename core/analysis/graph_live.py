"""Refresh one authorized graph from a single committed case revision."""

from copy import copy
from uuid import UUID

from django.db.models import Q
from django.http import Http404, HttpResponse
from django.utils.cache import patch_vary_headers

from cases.permissions import get_case_with_role
from phone.transcript import preceding_transcript_messages


def _live(request):
    return request.method == "GET" and request.headers.get("X-Pandect-Live") == "graph"


def _with_query(request, query):
    current = copy(request)
    current.GET = query
    current.META = request.META | {"QUERY_STRING": query.urlencode()}
    return current


def at_page(request, page):
    """Keep pagers, tabs and signed return links on the resolved page."""
    if (
        page is None
        or not _live(request)
        or request.GET.get("page", "1") == str(page.number)
    ):
        return request
    query = request.GET.copy()
    query["page"] = str(page.number)
    return _with_query(request, query)


def render(request, case_id, render_page):
    case, role = get_case_with_role(request.user, case_id)
    try:
        response = render_page(request, case)
    except Http404:
        # A selected branch can disappear independently of membership. Only
        # live refreshes can retreat to the current tab without that selection.
        if not _live(request) or not any(
            k in request.GET for k in ("group", "finding", "chosen")
        ):
            raise
        query = request.GET.copy()
        for key in (
            "group",
            "day",
            "page",
            "finding",
            "source",
            "passage_page",
            "source_return",
            "chosen",
            "compare",
        ):
            query.pop(key, None)
        if query.get("view") == "citation":
            query.pop("view")
        response = render_page(_with_query(request, query), case)
        response["X-Pandect-Graph-Reset"] = "1"
    if _live(request):
        current, current_role = get_case_with_role(request.user, case_id)
        if current_role != role:
            return HttpResponse(status=403)
        # A new revision may have committed between checking the selection,
        # counting originals, and rendering the source. Publish none of it.
        if current.activity.live_versions() != case.activity.live_versions():
            return HttpResponse(status=409)
        response["X-Pandect-Live"] = "graph"
    patch_vary_headers(response, ("X-Pandect-Live", "X-Pandect-Graph-Record"))
    return response


def finding_page_number(request, findings, selected, page_size):
    """Follow the selected finding in the catalogue's deterministic order."""
    if not _live(request) or not selected:
        return request.GET.get("page")
    try:
        key = UUID(selected)
    except ValueError:
        raise Http404 from None
    row = (
        findings.order_by()
        .filter(pk=key)
        .values("result__run__created_at", "result__run_id", "item_index")
        .first()
    )
    if row is None:
        raise Http404
    created, run_id = row["result__run__created_at"], row["result__run_id"]
    earlier = findings.filter(
        Q(result__run__created_at__gt=created)
        | Q(result__run__created_at=created, result__run_id__gt=run_id)
        | Q(result__run_id=run_id, item_index__lt=row["item_index"])
        | Q(result__run_id=run_id, item_index=row["item_index"], pk__lt=key)
    )
    return earlier.count() // page_size + 1


def record_page_number(request, rows, page_size, *, timeline=None):
    """Find the focused original within this authorized group and date only."""
    page = request.GET.get("page")
    value = request.headers.get("X-Pandect-Graph-Record")
    if not _live(request) or not value:
        return page
    try:
        pk = UUID(value)
    except ValueError:
        return page
    record = rows.filter(pk=pk)
    if timeline == "vehicle-location":
        anchor = record.values("observed_at").first()
        if anchor is None:
            return page
        stamp = anchor["observed_at"]
        before = Q(observed_at__lt=stamp) if stamp else Q(observed_at__isnull=False)
        earlier = rows.filter(before | Q(observed_at=stamp, pk__lt=pk))
    elif not record.exists():
        return page
    elif timeline == "text-message":
        earlier = preceding_transcript_messages(rows, pk)
    else:
        earlier = rows.filter(pk__lt=pk)
    return earlier.count() // page_size + 1
