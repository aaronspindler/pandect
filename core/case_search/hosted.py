"""Case authorization, configured routing and source verification for retrieval."""

import re
from datetime import timedelta
from itertools import zip_longest
from time import monotonic
from uuid import UUID

from django.utils import timezone

from cases.external import external_services_allowed
from cases.permissions import get_case_for_verified_user
from core.analysis.errors import AnalysisError
from core.models import HostedSearchIndex, HostedSearchItem
from core.usage_budget import reserve_request

from . import (
    annotations,
    cloudflare,
    conversations,
    discovery,
    lifecycle,
    material,
    ranking,
)
from .cloudflare import HostedSearchError
from .policy import authorize
from .receipt_keys import RECEIPT_FILENAME

RETRIEVAL_SECONDS = 15
MAX_CANDIDATES = 50
CANDIDATE_THRESHOLD = 0.33
# Never relax the score threshold for an explicit identifier or literal.
IDENTIFIER_QUERY = re.compile(r'[\d@"“”]')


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


EVIDENCE = ("original", "passage", "attachment")
INTERPRETATIONS = ("finding", "report", "record", "social", "trip", *annotations.TYPES)


def _scopes(filters, chat_scope, records):
    kind = filters.get("record_type")
    if kind in ("finding", "report", *annotations.TYPES):
        return [(kind,)]
    if chat_scope:
        if kind in (*material.RECORDS, "possible-trip"):
            return [INTERPRETATIONS]
        if kind:
            return [EVIDENCE]
        return [EVIDENCE, INTERPRETATIONS]
    return (
        [None]
        if records
        else [(*EVIDENCE, "finding", "report", "trip", *annotations.TYPES)]
    )


def _matching_chunks(chunks, coverage, *, compare):
    """The same vector floor and verification rules apply to every search scope."""
    scored = []
    for hit in chunks:
        details = hit.get("scoring_details") if isinstance(hit, dict) else None
        vector = details.get("vector_score") if isinstance(details, dict) else None
        if type(vector) not in (int, float) or not 0 <= vector <= 1:
            coverage["related_unverified"] = True
            continue
        scored.append((vector, hit))
    scored.sort(key=lambda row: row[0], reverse=True)
    return [
        (hit, vector < cloudflare.MATCH_THRESHOLD)
        for n, (vector, hit) in enumerate(scored)
        if vector >= cloudflare.MATCH_THRESHOLD
        or (compare and n < ranking.MAX_PASSAGES and vector >= CANDIDATE_THRESHOLD)
    ]


def _ranked(
    index, query, filters, limit, authorize_query, deadline, coverage, *, compare
):
    depth = min(MAX_CANDIDATES, limit * 2)
    authorize_query()
    reply = cloudflare.request(
        index,
        "POST",
        "/search",
        authorize_transfer=authorize_query,
        deadline=deadline,
        payload={
            "query": query,
            "ai_search_options": {
                "cache": {"enabled": False},
                "retrieval": {
                    "filters": filters,
                    "max_num_results": depth,
                    "retrieval_type": "vector",
                    "match_threshold": (
                        CANDIDATE_THRESHOLD if compare else cloudflare.MATCH_THRESHOLD
                    ),
                },
                "query_rewrite": {"enabled": False},
                "reranking": {"enabled": False},
            },
        },
    )
    authorize_query()
    if not isinstance(reply, dict) or not isinstance(reply.get("chunks"), list):
        raise HostedSearchError("search_response_invalid")
    ranked = _matching_chunks(
        reply["chunks"][:MAX_CANDIDATES], coverage, compare=compare
    )
    candidates = []
    for hit, fallback in ranked:
        item = hit.get("item")
        key = (
            cloudflare.receipt_filename(index, item.get("key"))
            if isinstance(item, dict)
            else None
        )
        text = hit.get("text") if key else None
        match = RECEIPT_FILENAME.fullmatch(key) if key else None
        if not match or not isinstance(text, str) or not text.strip():
            coverage["related_unverified"] = True
            continue
        # A chunk ID is not an item ID. The usual search response contains
        # only the item key. Check an explicit item ID if one is supplied.
        row = UUID(hex=match[1]), key, text, item.get("id"), fallback
        if row not in candidates:
            candidates.append(row)
        if len(candidates) >= depth:
            break
    return candidates


def passages(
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
    chat_scope=False,
    coverage=None,
    prefer_distinct_exchanges=False,
    chat_turn=None,
    warnings=None,
):
    """Rank verified passages. Keep each chunk's individual citations together."""
    from .exact import source_revision

    coverage = {} if coverage is None else coverage
    query = query.strip()
    if not query or len(query) > 2000 or not 1 <= limit <= 50:
        return []
    # Privacy checks and both chat rankings share the same budget.
    deadline = monotonic() + RETRIEVAL_SECONDS
    through = through or timezone.now()
    case = get_case_for_verified_user(actor.pk, case.pk)
    if case.search_index_deleted or not external_services_allowed(case):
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
    if (
        index is None
        or index.r2_bucket
        or index.status == "paused"
        or index.error_code in ("search_disabled", "search_configuration")
    ):
        if lifecycle.case_setting_changed(case) is None:
            raise HostedSearchError("search_configuration")
        raise HostedSearchError("search_preparing")
    authorize(case, index)
    if not index.provisioned:
        raise HostedSearchError("search_preparing")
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
    kind = filters.get("record_type")
    if kind and kind not in ("finding", "report", *annotations.TYPES):
        remote_filters["kind"] = kind

    def authorize_query(*, lock=False):
        current = get_case_for_verified_user(actor.pk, case.pk, lock=lock)
        authorize(current, index)
        if not HostedSearchIndex.objects.filter(
            pk=index.pk,
            retired=False,
            revision=index.revision,
            provisioned=True,
            account=index.account,
            namespace=index.namespace,
        ).exists():
            raise HostedSearchError("search_preparing")
        if authorize_transfer:
            authorize_transfer()
        return current

    if interactive:
        reserve_interactive_search(actor.pk, case.pk)
    route = None
    if (
        limit * 2 >= ranking.MAX_PASSAGES
        and not IDENTIFIER_QUERY.search(query)
        and ranking.comparable(query)
    ):
        route = ranking.execution()
    groups = {}
    for scope in _scopes(filters, chat_scope, records):
        scoped = remote_filters.copy()
        if scope:
            scoped["surface"] = scope[0] if len(scope) == 1 else {"$in": list(scope)}
        groups[scope] = _ranked(
            index,
            query,
            scoped,
            limit,
            authorize_query,
            deadline,
            coverage,
            compare=route is not None,
        )

    revision = source_revision(case)

    def authorize_ranking(*, lock=False):
        try:
            current = authorize_query(lock=lock)
        except HostedSearchError as exc:
            raise AnalysisError("execution_changed") from exc
        if (
            ranking.execution() != route
            or source_revision(current, lock=lock) != revision
        ):
            raise AnalysisError("execution_changed")
        return current

    requested = {row[0] for group in groups.values() for row in group}
    items = (
        HostedSearchItem.objects.select_related("source")
        .filter(
            source__index=index,
            source__group_leader__isnull=True,
            available_at__lte=through,
            status__in=("completed", "check"),
        )
        .in_bulk(requested)
    )
    if requested.difference(items):
        coverage["related_unverified"] = True
    # Never trust provider-side filtering. Interleave the rankings so repeated
    # interpretations cannot displace every independent source.
    rankings = [
        [
            row
            for row in group
            if row[0] in items and (not scope or items[row[0]].source.surface in scope)
        ]
        for scope, group in groups.items()
    ]
    checked = [
        _verified(
            case,
            items,
            candidates,
            through,
            filters,
            chat_scope,
            records,
            deadline,
            coverage,
            prefer_distinct_exchanges,
            warnings,
        )
        for candidates in rankings
    ]
    ordinary, weak = [
        [hit for row in zip_longest(*groups) for hit in row if hit]
        for groups in zip(*checked, strict=True)
    ]
    if len(ordinary) >= limit:
        # No spare rank. A weak passage cannot qualify, so keep it local.
        weak = []
    pool = ordinary + weak
    selected = {}
    if (
        route
        and pool
        and not coverage.get("related_unverified")
        and (
            len(pool) > 1
            or weak
            or len(pool[0]) > 1
            or len(pool[0][0][2]) > ranking.EXCERPT
        )
    ):
        selected = ranking.select(
            query,
            pool,
            actor_id=actor.pk,
            route=route,
            authorize=authorize_ranking,
            deadline=deadline,
            chat_turn=chat_turn,
        )
    results = ranking.refine(query, ordinary, weak, selected, limit)

    authorize_query()
    if source_revision(case) != revision:
        # A source could have changed after it was resolved but before the
        # remaining passages were checked. Do not expose that earlier version.
        coverage["related_unverified"] = True
        return []
    cloudflare.check_deadline(deadline)
    return results


def _verified(
    case,
    items,
    candidates,
    through,
    filters,
    chat_scope,
    records,
    deadline,
    coverage,
    prefer_distinct_exchanges,
    warnings,
):
    """Verify the bounded candidate page before focusing overlapping spans."""
    results = []
    seen = set()
    represented = set()
    deferred = []
    weak = []
    materials = {}
    for item_id, key, text, remote_id, fallback in candidates:
        cloudflare.check_deadline(deadline)
        item = items.get(item_id)
        if (
            item is None
            or item.filename != key
            or (remote_id is not None and remote_id != item.remote_id)
            or (item.source.surface in ("record", "social") and not records)
        ):
            coverage["related_unverified"] = True
            continue
        # A valid original outside this type filter is not a storage failure.
        # Findings can inherit the type of their citation and need a local read.
        if item.source.surface in ("original", "attachment") and (
            filters.get("record_type", item.source.kind) != item.source.kind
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
                coverage["related_unverified"] = True
                break
        found = materials[item_id]
        if (
            found is None
            or found.locator["version"] != item.version
            or material.corpus.digest(found.text) != item.digest
        ):
            coverage["related_unverified"] = True
            continue
        if isinstance(found, conversations.Exchange):
            matches = list(found.matches(text))
        else:
            offset = found.text.find(text)
            matches = []
            if offset >= 0 and found.text.find(text, offset + 1) < 0:
                matches.append((found, item.start + offset, text))
        if not matches:
            coverage["related_unverified"] = True
            continue
        passage = []
        for member, start, quote in matches:
            identity = ranking.source_version(member), start
            if identity not in seen:
                seen.add(identity)
                passage.append((member, start, quote))
        if not passage:
            continue
        if fallback:
            weak.append(passage)
            continue
        # Several provider chunks can come from the same conversation upload.
        # Only a verified citation earns that exchange its first turn.
        if prefer_distinct_exchanges and isinstance(found, conversations.Exchange):
            if item_id in represented:
                deferred.append(passage)
                continue
            represented.add(item_id)
        results.append(passage)
    return results + deferred, weak


def _message_body(member, start):
    return start < member.locator.get("metadata_start", 0) - 1


def _priority(hit, term):
    member, start, quote = hit
    boundary = member.locator.get("metadata_start", 0) - start
    if 1 < boundary < len(quote):
        # Showing a body excerpt must not give a metadata match body priority.
        if anchor := ranking.match_anchor(quote, term):
            start += anchor[0]
    return _message_body(member, start), term in quote.casefold()


def _within_passage(hit, term, distance=0):
    return _priority(hit, term), -distance, len(hit[2].strip())


def preview_index(passage, query):
    """Prefer dialogue, then a literal match, then a longer contextual line."""
    if isinstance(passage, ranking.SelectedPassage):
        return passage.preview
    term = query.strip().casefold()
    return max(range(len(passage)), key=lambda i: _within_passage(passage[i], term))


def _question_citations(hits, previews, term):
    """Keep direct metadata matches. Use dialogue for surrounding context."""
    bodies = {}
    for hit in hits:
        member, start, _ = hit
        if member.message and _message_body(member, start):
            bodies.setdefault(ranking.source_version(member), hit)

    # A later chunk can quote the body of an earlier metadata preview.
    # Keep the earlier rank and cite that body once, at its verified offset.
    ordered = {}
    for index, hit in enumerate(hits):
        member, start, quote = hit
        key = ranking.source_version(member)
        if (
            member.message
            and not _message_body(member, start)
            and term not in quote.casefold()
        ):
            if index >= previews:
                continue
            hit = bodies.get(key, hit)
        ordered[key, hit[1]] = hit
    return list(ordered.values())


def hits(case, actor, query, *, limit=8, **options):
    """Fit the verified supporting lines and other passages into the same slots."""
    ranked = passages(
        case, actor, query, limit=limit, prefer_distinct_exchanges=True, **options
    )
    term = query.strip().casefold()
    question = ranking.comparable(query)
    selected = any(isinstance(p, ranking.SelectedPassage) for p in ranked)
    weak_context = None
    context_limit = limit
    supporting = []
    neighbours = []
    for index, passage in enumerate(ranked):
        if isinstance(passage, ranking.SelectedPassage):
            if passage.weak:
                # Only explicitly quoted weak lines qualify as individual sources.
                ranked[index] = passage.citations
                if len(passage.citations) == 2:
                    weak_context = passage.citations[1]
                else:
                    # A standalone suggestion provides no support for
                    # neighbouring material. Keep previews and literal hits.
                    context_limit = len(ranked)
                continue
            supporting.extend(passage.citations)
            # A single reply needs its immediate context. The rest of
            # the exchange remains expandable in case search.
            nearby = []
            if len(passage.citations) == 1:
                for pos in (passage.preview - 1, passage.preview + 1):
                    if 0 <= pos < len(passage) and _message_body(*passage[pos][:2]):
                        nearby.append(passage[pos])
                if nearby:
                    neighbours.append(nearby[0])
            visible = passage.citations + nearby
            ranked[index] = visible + [
                row
                for row in passage
                if row not in visible and term in row[2].casefold()
            ]
            continue
        if len(passage) < 2:
            continue
        preview = preview_index(passage, query)
        if question:
            positions = sorted(
                range(len(passage)),
                key=lambda i: _within_passage(passage[i], term, abs(i - preview)),
                reverse=True,
            )
            ranked[index] = [passage[i] for i in positions]
        else:
            ranked[index] = [
                passage[preview],
                *passage[:preview],
                *passage[preview + 1 :],
            ]
    if question and weak_context is not None:
        ordinary = sum(map(len, ranked)) - 2
        pairs = sum(min(2, len(passage)) for passage in ranked)
        context_limit = min(limit, max(ordinary, pairs))

    # Keep quoted sources first, then the immediate context of each
    # selected reply before other previews fill the Chat allowance.
    supporting.extend(neighbours)
    results = supporting.copy()
    for depth, layer in enumerate(zip_longest(*ranked)):
        candidates = [i for i, hit in enumerate(layer) if hit and hit not in supporting]
        if question and results and len(results) + len(candidates) > context_limit:
            if depth == 0:
                # Cited context can fill slots before the first round.
                # Protect literal hits and keep other previews in rank order.
                candidates.sort(key=lambda i: term not in layer[i][2].casefold())
            else:
                candidates.sort(
                    key=lambda i: (
                        _priority(layer[i], term),
                        layer[i] is not weak_context,
                        ranking.match_anchor(ranked[i][0][2], term) is not None,
                    ),
                    reverse=True,
                )
            remaining = max(0, context_limit - len(results))
            candidates[remaining:] = [
                i for i in candidates[remaining:] if term in layer[i][2].casefold()
            ]
        results.extend(layer[i] for i in candidates)
        if len(results) >= limit:
            break
    results = results[:limit]
    # When every slot went to a distinct source, preserve the top short
    # exchange. Replacing one of several windows from the same source can
    # expand the context after Chat merges overlapping windows.
    if (
        question
        and len(ranked) == limit >= 2
        and len(ranked[0]) == 2
        and not selected
        and len({ranking.source_version(m) for m, _, _ in results}) == limit
        and all(m.message and _message_body(m, start) for m, start, _ in ranked[0])
        and term not in results[-1][2].casefold()
        # A picker counts originals, even when distinct versions matched.
        and (options.get("chat_scope") or discovery.last_hit_adds_one_choice(results))
    ):
        results = ranked[0] + results[1:-1]
    return _question_citations(results, len(ranked), term)


def search(
    case,
    actor,
    query,
    *,
    through=None,
    limit=8,
    filters=None,
    authorize_transfer=None,
    chat_scope=False,
    coverage=None,
    chat_turn=None,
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
            chat_scope=chat_scope,
            coverage=coverage,
            chat_turn=chat_turn,
        )
    ]
