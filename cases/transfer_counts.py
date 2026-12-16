"""Validate and recheck portable Evidence chat counts against the imported case."""

from itertools import batched
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.analysis.errors import AnalysisError
from core.case_search import exact
from core.evidence_chat.engine_counts import count_summary, count_terms
from core.evidence_chat.search_budget import timed_query
from core.evidence_chat.search_scope import (
    question_filters,
    review_filter_problem,
    search_filters,
)
from core.evidence_chat.services import reply_available
from core.models import ChatTurn, ImportantNote

from .transfer_records import CHAT_SEARCH_FLAGS, HASH, GraphError, note_parents

# One bounded local verification pass for the entire package. Never replay a
# remote request, stored execution permission, or continuation from another site.
MAX_SCOPES = 128
VERIFY_SECONDS = 45
SCOPE = {"query", "record_type", "body_only"}
TOTALS = {"records", "occurrences", "complete", "missing"}


def check_count(turn):
    """Keep only reproducible search terms, typed totals and coverage metadata."""
    plan = turn.plan
    if "selected_evidence" in plan and (
        "exact_count" in plan or "count_revision" in plan
    ):
        raise GraphError("A selected evidence reply cannot include a case count.")
    if any(type(plan[key]) is not bool for key in CHAT_SEARCH_FLAGS if key in plan):
        raise GraphError("Invalid saved search coverage.")
    revision = plan.get("count_revision")
    if revision is not None and (
        type(revision) is not str or not HASH.fullmatch(revision)
    ):
        raise GraphError("Invalid saved count revision.")
    if "exact_count" not in plan:
        return
    count = plan["exact_count"]
    zone = plan.get("timezone", "UTC")
    if (
        type(count) is not dict
        or not SCOPE <= count.keys()
        or type(count["query"]) is not str
        or not 0 < len(count["query"]) <= 200
        or type(count["record_type"]) is not str
        or count["body_only"] is not (count["record_type"] == "text-message")
        or type(zone) is not str
        or len(zone) > 128
        or turn.include_archived
    ):
        raise GraphError("Invalid saved count scope.")
    try:
        ZoneInfo(zone)
    except ValueError, ZoneInfoNotFoundError:
        raise GraphError("Invalid saved count time zone.") from None
    if (
        review_filter_problem(turn.question)
        or count_terms(turn.question) != (count["query"], count["record_type"])
        or search_filters(turn.question, zone).get("record_type", count["record_type"])
        != count["record_type"]
    ):
        raise GraphError("The saved count does not match its question.")
    if count.keys() != SCOPE:
        if (
            count.keys()
            not in (SCOPE | TOTALS, SCOPE | TOTALS | {"partial_extractions"})
            or any(
                type(count[key]) is not int or not 0 <= count[key] < 2**63
                for key in count.keys() - SCOPE - {"complete"}
            )
            or count["records"] > count["occurrences"]
            or bool(count["records"]) != bool(count["occurrences"])
            or count["complete"]
            is not (not count["missing"] and not count.get("partial_extractions"))
        ):
            raise GraphError("Invalid saved count totals.")
    if turn.status == "complete" and (
        "count_revision" not in plan
        or plan.get("exact_unavailable", False) != ("records" not in count)
        or plan.get("exact_incomplete", False) != (count.get("complete") is False)
        or turn.answer.get("summary") != count_summary(count)
        or any(turn.answer.get(key) for key in ("claims", "lead", "clarification"))
    ):
        raise GraphError("Invalid saved count reply.")


def _recount(case, owner, count, filters, remaining, notes_through):
    """Search the current destination, including changes after the source cutoff."""
    try:
        with timed_query(seconds=remaining):
            cursor = ""
            while True:
                result = exact.search(
                    case,
                    owner,
                    count["query"],
                    filters=filters,
                    body_only=count["body_only"],
                    notes_through=notes_through,
                    page_size=0,
                    cursor=cursor,
                )
                if result.stale:
                    return None
                if not result.cursor:
                    return result
                cursor = result.cursor
    except AnalysisError:
        return None


def rebind_counts(case, owner, available, annotation_ids=()):
    """Recompute local revisions after publication cleared every imported stamp."""
    expected = set(available)
    revisions = {}
    verified = {}
    deadline = monotonic() + VERIFY_SECONDS
    turns = ChatTurn.objects.filter(
        case=case, status="complete", plan__has_key="exact_count"
    ).order_by("created_at", "pk")

    def revision_for(turn, *, notes_through=None):
        count = turn.plan["exact_count"]
        body_only = count["body_only"]
        if "records" not in count:
            # This historical reply explicitly reports that no total was verified.
            if notes_through is not None:
                return exact.source_revision(case, notes_through=notes_through)
            if body_only not in revisions:
                revisions[body_only] = exact.source_revision(case, body_only=body_only)
            return revisions[body_only]
        filters = question_filters(turn)
        scope = (
            count["query"],
            body_only,
            tuple(sorted(filters.items())),
            notes_through,
        )
        if scope not in verified and len(verified) < MAX_SCOPES:
            remaining = deadline - monotonic()
            if remaining >= 0.01:
                verified[scope] = _recount(
                    case, owner, count, filters, remaining, notes_through
                )
        result = verified.get(scope)
        if result is None or any(
            count.get(field, 0) != getattr(result, field)
            for field in (*TOTALS, "partial_extractions")
        ):
            return None
        return result.source_revision

    latest_note = (
        ImportantNote.objects.filter(item__case=case)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    annotations = set(annotation_ids)

    def bind(turn):
        key = str(turn.pk)
        if key in annotations:
            stamp = revision_for(turn, notes_through=turn.created_at)
            if not stamp or stamp == exact.source_revision(case):
                return False
        elif key in expected:
            # A newer note invalidates a case-wide count even if it adds no hits.
            body_only = turn.plan["exact_count"]["body_only"]
            if not body_only and latest_note and turn.created_at < latest_note:
                expected.remove(key)
                return False
            stamp = revision_for(turn)
            if not stamp:
                expected.remove(key)
                return False
        else:
            return False
        turn.plan["count_revision"] = stamp
        return True

    if latest_note:
        # Verify actual note-bearing parents in chronological order, including
        # message-only counts that remain current. A later count may use the
        # note, so publish each local stamp before checking the next parent.
        parents = note_parents(case.pk)
        for turn in turns.filter(pk__in=parents).iterator(chunk_size=64):
            if not bind(turn):
                continue
            turn.case = case
            restricted = str(turn.pk) in annotations
            if reply_available(turn, for_annotation=restricted) and (
                not restricted or not reply_available(turn)
            ):
                turns.filter(pk=turn.pk).update(plan=turn.plan)
        turns = turns.exclude(pk__in=parents)

    rows = turns.only("question", "plan", "created_at").iterator(chunk_size=64)
    for batch in batched(rows, 64, strict=False):
        updates = [turn for turn in batch if str(turn.pk) in expected and bind(turn)]
        if updates:
            ChatTurn.objects.bulk_update(updates, ["plan"], batch_size=64)
    return sorted(expected)
