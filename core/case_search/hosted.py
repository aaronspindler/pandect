"""Case authorization, configured routing and source verification for retrieval."""

from datetime import timedelta
from uuid import UUID

from django.utils import timezone

from cases.external import external_services_allowed
from cases.permissions import get_case_for_verified_user
from core.models import HostedSearchIndex, HostedSearchItem
from core.usage_budget import reserve_request

from . import cloudflare, lifecycle, material
from .cloudflare import HostedSearchError
from .policy import authorize
from .receipt_keys import RECEIPT_FILENAME


def reserve_interactive_search(actor_id, case_id):
    # Each case search uses three upstream requests. Preserve most of the
    # provider account's sustained capacity for indexing and retained work.
    if not reserve_request(
        "interactive-search",
        actor_id,
        case_id,
        installation_limit=36,
        account_limit=16,
        case_limit=24,
        window=timedelta(minutes=1),
    ):
        raise HostedSearchError("search_view_budget")


def hits(
    case,
    actor,
    query,
    *,
    through=None,
    limit=8,
    filters=None,
    records=False,
    interactive=False,
    authorize_transfer=None,
    deadline=None,
    omit_record_notes=False,
    chat_scope=False,
    warnings=None,
):
    query = query.strip()
    if not query or len(query) > 2000 or not 1 <= limit <= 50:
        return []
    if deadline is not None:
        cloudflare.check_deadline(deadline)
    through = through or timezone.now()
    case = get_case_for_verified_user(actor.pk, case.pk)
    if not external_services_allowed(case):
        raise HostedSearchError("search_disabled")
    destination = cloudflare.configured_destination()
    if destination is None:
        raise HostedSearchError("search_configuration")
    index = HostedSearchIndex.objects.filter(
        case_key=case.pk,
        revision=case.external_ai_revision,
        retired=False,
        **destination,
    ).first()
    if index is None or index.error_code == "search_disabled":
        if lifecycle.case_setting_changed(case) is None:
            raise HostedSearchError("search_configuration")
        raise HostedSearchError("search_preparing")
    authorize(case, index)
    if (
        index.status != "ready"
        and not HostedSearchItem.objects.filter(
            source__index=index, status__in=("completed", "check")
        ).exists()
    ):
        raise HostedSearchError(index.error_code or "search_preparing")
    filters = {k: v for k, v in (filters or {}).items() if v}
    remote_filters = {"pub": {"$lte": through.timestamp()}}
    if start := filters.get("start"):
        remote_filters["to_at"] = {"$gte": start.timestamp()}
    if end := filters.get("end"):
        remote_filters["from_at"] = {"$lt": end.timestamp()}
    if kind := filters.get("record_type"):
        remote_filters["surface" if kind in ("finding", "report") else "kind"] = kind
    if not records and "surface" not in remote_filters:
        remote_filters["surface"] = {"$nin": ["record", "social"]}

    def authorize_query():
        authorize(get_case_for_verified_user(actor.pk, case.pk), index)
        if authorize_transfer:
            authorize_transfer()

    authorize_query()
    if interactive:
        reserve_interactive_search(actor.pk, case.pk)
    reply = cloudflare.request(
        index,
        "POST",
        "/search",
        authorize_transfer=authorize_query,
        **({"deadline": deadline} if deadline is not None else {}),
        payload={
            "query": query,
            "ai_search_options": {
                "cache": {"enabled": False},
                "retrieval": {
                    "filters": remote_filters,
                    "max_num_results": min(50, limit * 2),
                    "retrieval_type": "hybrid",
                    "match_threshold": cloudflare.MATCH_THRESHOLD,
                    "keyword_match_mode": index.keyword_match_mode,
                },
                "query_rewrite": {"enabled": False},
                "reranking": {"enabled": False},
            },
        },
    )
    if authorize_transfer:
        authorize_transfer()
    if not isinstance(reply, dict) or not isinstance(reply.get("chunks"), list):
        raise HostedSearchError("search_response_invalid")
    case = get_case_for_verified_user(actor.pk, case.pk)
    authorize(case, index)
    candidates = []
    for hit in reply["chunks"][:50]:
        if not isinstance(hit, dict) or not isinstance(hit.get("item"), dict):
            continue
        key = cloudflare.receipt_filename(index, hit["item"].get("key"))
        text = hit.get("text")
        if not isinstance(key, str) or not isinstance(text, str) or not text.strip():
            continue
        if match := RECEIPT_FILENAME.fullmatch(key):
            candidates.append((UUID(hex=match[1]), key, text))

    items = (
        HostedSearchItem.objects.select_related("source")
        .filter(
            source__index=index,
            available_at__lte=through,
            status__in=("completed", "check"),
        )
        .in_bulk({item_id for item_id, _, _ in candidates})
    )
    results = []
    seen = set()
    materials = {}
    note_free_records = {}
    for item_id, key, text in candidates:
        if deadline is not None:
            cloudflare.check_deadline(deadline)
        item = items.get(item_id)
        if (
            item is None
            or item.filename != key
            or (item.source.surface in ("record", "social") and not records)
        ):
            continue
        if item_id not in materials:
            try:
                materials[item_id] = material.read(
                    case,
                    item.source,
                    item.start,
                    through=through,
                    filters=filters,
                    chat_scope=chat_scope,
                    warnings=warnings,
                )
            except HostedSearchError as exc:
                # Keep earlier hits only when the caller can flag partial coverage.
                if warnings is None or exc.code != "search_storage_unavailable":
                    raise
                warnings.add(exc.code)
                break
        found = materials[item_id]
        if (
            found is None
            or found.locator["version"] != item.version
            or material.corpus.digest(found.text) != item.digest
        ):
            continue
        offset = found.text.find(text)
        if offset < 0 or found.text.find(text, offset + 1) >= 0:
            continue
        if omit_record_notes and item.source.surface == "record":
            if item_id not in note_free_records:
                note_free_records[item_id] = material.read(
                    case,
                    item.source,
                    item.start,
                    through=through,
                    filters=filters,
                    omit_record_notes=True,
                )
            if (found := note_free_records[item_id]) is None:
                continue
            excerpt = found.text[offset : offset + len(text)]
            if not excerpt.strip() or not text.startswith(excerpt):
                continue
            text = excerpt
        start = item.start + offset
        identity = (found.locator["key"], start)
        if identity not in seen:
            seen.add(identity)
            results.append((found, start, text))
            if len(results) >= limit:
                break
    authorize(get_case_for_verified_user(actor.pk, case.pk), index)
    if not HostedSearchIndex.objects.filter(
        pk=index.pk, retired=False, revision=index.revision
    ).exists():
        raise HostedSearchError("search_preparing")
    if deadline is not None:
        cloudflare.check_deadline(deadline)
    return results


def search(
    case,
    actor,
    query,
    *,
    through=None,
    limit=8,
    filters=None,
    authorize_transfer=None,
    omit_record_notes=False,
    chat_scope=False,
):
    return [
        (found.locator, start)
        for found, start, _ in hits(
            case,
            actor,
            query,
            through=through,
            limit=limit,
            filters=filters,
            authorize_transfer=authorize_transfer,
            records=True,
            omit_record_notes=omit_record_notes,
            chat_scope=chat_scope,
        )
    ]
