"""Paginated evidence collections shared by readers and person records."""

from itertools import islice

from django.core.paginator import Paginator
from django.db.models import Case, CharField, Q, Value, When
from django.urls import reverse

from core.case_search.discovery import Discovery, discover, literal_query
from core.evidence.navigation import collection_params
from core.evidence.queries import (
    matching_checksum,
    person_evidence,
    ranked_originals,
    scoped_evidence,
    selected_person,
)
from core.evidence.types import (
    COMMUNICATION_KINDS,
    KIND_LABELS,
    KINDS,
)
from core.evidence.workspace_rows import attach_workspace_rows
from core.models import ImportantItem
from phone.presentation import message_labels

PAGE_SIZE = 25


def original_page(case, kind, item):
    """Count records ahead of an original in the unfiltered collection on demand."""
    earlier = []
    for other in KINDS:
        before = Q(created_at__gt=item.created_at)
        if other < kind:
            before |= Q(created_at=item.created_at)
        elif other == kind:
            before |= Q(created_at=item.created_at, pk__lt=item.pk)
        earlier.append(
            scoped_evidence(case, other)
            .filter(before, is_archived=item.is_archived)
            .order_by()
            .values("pk")
        )
    return 1 + earlier[0].union(*earlier[1:], all=True).count() // PAGE_SIZE


def person_attribution(kind, person):
    if person and kind == "document":
        return Value("Travel manifest", output_field=CharField())
    if person and kind in COMMUNICATION_KINDS:
        return Case(
            When(sender=person, recipient=person, then=Value("Both")),
            When(sender=person, then=Value("Sender")),
            When(recipient=person, then=Value("Recipient")),
            default=Value(""),
            output_field=CharField(),
        )
    return Value(
        "Location" if person and kind == "person-location" else "",
        output_field=CharField(),
    )


def _collection_rows(queryset, kind, person=None):
    return (
        queryset.order_by()
        .annotate(
            kind=Value(kind, output_field=CharField()),
            association=person_attribution(kind, person),
        )
        .values(
            "id",
            "title",
            "created_at",
            "is_archived",
            "kind",
            "sha256",
            "association",
        )
    )


def _message_titles(case, rows):
    message_ids = [row["id"] for row in rows if row["kind"] == "text-message"]
    message_titles = message_labels(case, message_ids)
    for row in rows:
        if row["kind"] == "text-message":
            row["title"] = message_titles.get(row["id"], row["title"])


def latest_evidence(case, limit=3):
    """Bound each evidence type before merging. The home page needs no count."""
    queries = [
        _collection_rows(
            scoped_evidence(case, kind).filter(is_archived=False), kind
        ).order_by("-created_at", "id")[:limit]
        for kind in KINDS
    ]
    rows = list(
        queries[0]
        .union(*queries[1:], all=True)
        .order_by("-created_at", "kind", "id")[:limit]
    )
    _message_titles(case, rows)
    for row in rows:
        row["label"] = KIND_LABELS[row["kind"]]
        row["record_type"] = "Evidence"
        row["url"] = reverse(
            "core:evidence:detail", args=[case.pk, row["kind"], row["id"]]
        )
    return rows


def evidence_page(queries, number, results):
    """Keep related originals in retrieval order. Local lists page by creation date."""
    if results.index is not None:
        ranked = ranked_originals(queries, results.excerpts)
        rows = [row for _, row in islice(ranked, PAGE_SIZE)]
        return Paginator(rows, PAGE_SIZE).page(1)
    queries = list(queries.values())
    combined = (
        queries[0].union(*queries[1:], all=True).order_by("-created_at", "kind", "id")
    )
    page = Paginator(combined, PAGE_SIZE).get_page(number)
    if len(queries) > 1 and (stop := page.end_index()):
        start = page.start_index() - 1
        # A row beyond the first `stop` of its kind cannot reach this page.
        bounded = [query.order_by("-created_at", "id")[:stop] for query in queries]
        page.object_list = (
            bounded[0]
            .union(*bounded[1:], all=True)
            .order_by("-created_at", "kind", "id")[start:stop]
        )
    return page


def collection_context(
    case,
    params,
    *,
    actor=None,
    workspace_rows=False,
    important_only=False,
    results=None,
):
    query = literal_query(params.get("q", ""))
    checksum = params.get("checksum", "")[:64]
    selected_kind = params.get("type", "")
    if selected_kind not in KINDS:
        selected_kind = ""
    state = params.get("state", "active")
    if state not in {"active", "archived", "all"}:
        state = "active"
    person = selected_person(case, params.get("person"))
    if query and state == "archived":
        results = Discovery(notice="Keyword search covers active evidence only.")
    elif results is None:
        results = discover(case, actor, query, kind=selected_kind)
    queries = {}
    for kind in KINDS:
        if selected_kind and kind != selected_kind:
            continue
        queryset = scoped_evidence(case, kind)
        if important_only:
            queryset = queryset.filter(
                pk__in=ImportantItem.objects.filter(
                    case=case, marked_at__isnull=False, evidence_kind=kind
                ).values("evidence_id")
            )
        if checksum:
            queryset = matching_checksum(queryset, checksum)
        if person:
            queryset = person_evidence(queryset, person)
        if state != "all":
            queryset = queryset.filter(is_archived=state == "archived")
        if query and not results.notice and results.index is None:
            queryset = queryset.filter(pk__in=results.evidence[kind])
        queries[kind] = _collection_rows(queryset, kind, person)
    page = evidence_page(queries, params.get("page"), results)
    rows = list(page.object_list)
    results.load_excerpts(
        case, actor, query, (f"{row['kind']}:{row['id']}" for row in rows)
    )
    if workspace_rows:
        attach_workspace_rows(case, rows)
    else:
        _message_titles(case, rows)
    params = collection_params(params)
    suffix = "?" + params.urlencode() if params else ""
    for row in rows:
        row["label"] = KIND_LABELS[row["kind"]]
        hit = results.excerpts.get((row["kind"], str(row["id"])))
        row["content_match"] = hit
        # A short message's entire body can already be its display title.
        if (
            row["kind"] == "text-message"
            and hit
            and hit.get("message")
            and hit.get("match")
            and hit["excerpt"] == row["title"]
            and not hit["clipped_start"]
            and not hit["clipped_end"]
        ):
            row["match_in_title"] = True
        row["url"] = (
            reverse(
                "core:evidence:detail",
                kwargs={
                    "case_id": case.pk,
                    "kind": row["kind"],
                    "evidence_id": row["id"],
                },
            )
            + suffix
        )
    pagination = {}
    for name, number in (
        ("previous", page.previous_page_number() if page.has_previous() else None),
        ("next", page.next_page_number() if page.has_next() else None),
    ):
        if number is not None:
            page_params = params.copy()
            page_params["page"] = number
            pagination[name] = "?" + page_params.urlencode()
    return {
        "rows": rows,
        "page_obj": page,
        "pagination": pagination,
        "pagination_query": params,
        "query": query,
        "search_notice": results.notice,
        "checksum": checksum,
        "selected_kind": selected_kind,
        "selected_kind_label": KIND_LABELS.get(selected_kind),
        "state": state,
        "selected_person": person,
        "filters_applied": bool(selected_kind or person or state != "active"),
        "kind_choices": KIND_LABELS.items(),
        "list_suffix": suffix,
        "list_url": reverse("core:evidence:list", kwargs={"case_id": case.pk}) + suffix,
    }
