"""Plan and execute case-scoped evidence deletion for product and admin workflows."""

import logging
from functools import partial
from itertools import batched

from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import Exists, Func, JSONField, OuterRef, Q, TextField, Value
from django.db.models.deletion import ProtectedError
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.http import Http404

from cases.deletion import (
    BoundedCaseDelete,
    CaseDeletionBlocked,
    CaseDeletionTooLarge,
    collected_querysets,
    deletion_records,
    outside_case,
)
from cases.permissions import get_case
from core.evidence.deletion_inventory import build_inventory
from core.evidence.deletion_plan import CASE_CONFLICT, DeletionPlan, bounded_rows
from core.evidence.deletion_sources import (
    affected_trips,
    collect_imports,
    conversation_reports,
    evidence_roots,
    message_matches,
)
from core.evidence.queries import scoped_evidence
from core.evidence.types import KINDS
from core.models import (
    AnalysisRun,
    ChatSource,
    ChatTurn,
    DeletionReview,
    EvidenceChat,
    ImportantItem,
)
from geo.models import VehicleTrip
from phone.models import (
    CommunicationContext,
    ConversationDeletion,
    ConversationSession,
    ConversationSessionMember,
)

logger = logging.getLogger("pandect.evidence")

CHANGED = (
    "What will be removed has changed. Review the updated inventory and confirm again."
)
DELETION_ROW_LIMIT = 10_000
DELETION_BYTE_LIMIT = 16 * 1024**2
DELETION_TOO_LARGE = (
    "This selection exceeds the safe deletion inventory limit. "
    "Select fewer records, or ask an operator for help with a single record."
)


def _direct_run_ids(case_id, runs, selections, generation_ids, session_ids, collector):
    if len(selections) + len(generation_ids) + len(session_ids) <= 64:
        match = Q(pk__in=[])
        for kind, key in selections:
            match |= Q(inputs__contains=[{"kind": kind, "evidence_id": key}])
        for key in generation_ids:
            match |= Q(
                operation="journey_claims",
                parameters__contains={
                    "groups": [{"origin": "trip", "generation_id": key}]
                },
            )
        for key in session_ids:
            match |= Q(parameters__contains={"_saved_session_range": {"session": key}})
        return set(
            bounded_rows(runs.filter(match).values_list("pk", flat=True), collector)
        )

    # Imported roots can have many source IDs. Compare their typed keys in
    # PostgreSQL without one containment predicate per key or loading run JSON.
    kinds, keys = zip(*selections, strict=True) if selections else ([], [])
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH selected(kind, key) AS (
                SELECT * FROM unnest(%s::text[], %s::text[])
            )
            SELECT r.id
            FROM core_analysisrun r
            WHERE r.case_id = %s AND (
                EXISTS (
                    SELECT 1 FROM jsonb_array_elements(r.inputs) AS source
                    JOIN selected
                      ON source->>'kind' = selected.kind
                     AND source->>'evidence_id' = selected.key
                )
                OR (
                    r.operation = 'journey_claims' AND EXISTS (
                        SELECT 1 FROM jsonb_array_elements(
                            COALESCE(r.parameters->'groups', '[]'::jsonb)
                        ) AS trip
                        WHERE trip->>'origin' = 'trip'
                          AND trip->>'generation_id' = ANY(%s::text[])
                    )
                )
                OR r.parameters->'_saved_session_range'->>'session' = ANY(%s::text[])
            )
            LIMIT %s
            """,
            (
                list(kinds),
                list(keys),
                case_id,
                list(generation_ids),
                list(session_ids),
                collector.rows_left + 1,
            ),
        )
        collector.reserve(cursor.rowcount)
        return {run_id for (run_id,) in cursor}


def _analysis_runs(case_id, selections, generation_ids, session_ids, collector):
    runs = AnalysisRun.objects.filter(case_id=case_id).order_by()
    ids = _direct_run_ids(
        case_id, runs, selections, generation_ids, session_ids, collector
    )
    pending = ids.copy()
    while pending:
        found = set()
        for batch in batched(pending, 1000, strict=False):
            results = runs.filter(pk__in=batch, result__isnull=False).values_list(
                "result__pk", flat=True
            )
            for result_ids in batched(results.iterator(), 64, strict=False):
                dependent = Q()
                for result_id in result_ids:
                    ref = {"result_id": str(result_id)}
                    dependent |= Q(inputs__contains=[ref]) | Q(
                        parameters__contains={"finding_refs": [ref]}
                    )
                found.update(
                    bounded_rows(
                        runs.filter(dependent)
                        .exclude(pk__in=ids | found)
                        .values_list("pk", flat=True),
                        collector,
                    )
                )
        pending = found - ids
        ids.update(pending)
    return runs.filter(pk__in=ids).only("id", "case_id", "operation", "status")


def plan_deletion(item, kind):
    return plan_deletions([item], kind)


def plan_deletions(
    items, kind, *, row_limit=None, byte_limit=None, conversation_pair=None
):
    """Plan one evidence type within one case, collecting shared dependents once."""
    item = items[0]
    collector = BoundedCaseDelete(
        using=item._state.db,
        origin=item,
        force_collection=True,
        row_limit=DELETION_ROW_LIMIT if row_limit is None else row_limit,
    )
    plan = DeletionPlan(items, kind, collector)
    try:
        collector.reserve(len(items))
        return _inventory(
            plan,
            DELETION_BYTE_LIMIT if byte_limit is None else byte_limit,
            conversation_pair=conversation_pair,
        )
    except CaseDeletionBlocked as exc:
        plan.entries.clear()
        plan.blocker = str(exc)
        return plan
    except CaseDeletionTooLarge:
        return DeletionPlan(items, kind, None, blocker=DELETION_TOO_LARGE)


def _marked_evidence(roots, generations):
    marked_evidence = Q()
    for root_kind, objects in roots.items():
        if objects:
            marked_evidence |= Q(
                evidence_kind=root_kind, evidence_id__in=[obj.pk for obj in objects]
            )
    if roots.get("vehicle-location"):
        # Removing a contributing original retires its whole trip generation.
        marked_evidence |= Q(
            evidence_kind="possible-trip",
            evidence_id__in=VehicleTrip.objects.filter(
                generation__in=generations
            ).values("pk"),
        )
    return marked_evidence


def _followups(affected):
    # A follow-up may quote or paraphrase its earlier conversation.
    return ChatTurn.objects.filter(
        Exists(
            ChatTurn.objects.filter(
                affected, chat_id=OuterRef("chat_id"), ordinal__lte=OuterRef("ordinal")
            )
        )
    )


def _dependent_replies(affected, collector):
    # A note on a reply can be cited in a different thread, whose follow-ups
    # can themselves have notes. Only revisit newly affected threads.
    notes = ChatSource.objects.filter(
        evidence_kind="note", locator__has_key="chat_turn_id"
    ).alias(target=KT("locator__chat_turn_id"))
    pending = _followups(affected)
    seen = set()
    while True:
        targets = pending.annotate(key=Cast("pk", TextField())).values("key")
        citations = notes.filter(target__in=targets).exclude(turn_id__in=seen)
        added = set(
            bounded_rows(citations.values_list("turn_id", flat=True), collector)
        )
        if not added:
            return _followups(affected | Q(pk__in=seen))
        seen.update(added)
        pending = _followups(Q(pk__in=added))


def _affected_chats(plan, roots, message_ids, marked_evidence, runs, session_ids):
    item, items, kind, collector = plan.item, plan.items, plan.kind, plan.collector
    # Every derived surface retains its analysis result. Deleting one of its
    # inputs also deletes that result through the dependency walk above.
    removed_source_metadata = Q()
    if kind in {"document", "image"}:
        # An original message can survive a deleted dependency of an older citation.
        cited_messages = (
            ChatSource.objects.filter(case_id=item.case_id)
            .alias(
                dependency_ids=Func(
                    "locator",
                    Value(f'$.dependencies[*] ? (@.kind == "{kind}").id'),
                    function="jsonb_path_query_array",
                    output_field=JSONField(),
                )
            )
            .filter(
                dependency_ids__has_any_keys=[str(original.pk) for original in items]
            )
        )
        removed_source_metadata = Q(pk__in=cited_messages.values("pk"))
    affected_sources = ChatSource.objects.filter(
        marked_evidence
        | Q(result_id__in=runs.values("result__pk"))
        | Q(locator__session_id__in=session_ids)
        | removed_source_metadata
    )
    affected = Q(pk__in=affected_sources.values("turn_id"))
    from core.models import ChatSelectionMember

    selected_roots = Q()
    note_roots = Q()
    for root_kind, objects in roots.items():
        if objects:
            ids = [obj.pk for obj in objects]
            selected_roots |= Q(kind=root_kind, evidence_id__in=ids)
            # An evidence note has exactly one typed original dependency.
            note_roots |= Q(
                locator__dependencies__0__kind=root_kind,
                original_id__in=[str(pk) for pk in ids],
            )
    if selected_roots:
        cited_notes = ChatSource.objects.alias(
            original_id=KT("locator__dependencies__0__id")
        ).filter(note_roots, evidence_kind="note")
        affected |= Q(pk__in=cited_notes.values("turn_id"))
        # All later answers from this thread are included below, including
        # replies that reused the original selection for a new comparison.
        affected |= Q(
            pk__in=ChatSelectionMember.objects.filter(
                selected_roots, turn__case=item.case, turn__chat__case=item.case
            ).values("turn_id")
        )
    if message_ids:
        from core.evidence_chat.recorded import deletion_dependencies

        recorded_turns = list(
            deletion_dependencies(
                item.case, message_ids, check_candidates=collector.check_rows
            )
        )
        affected |= Q(pk__in=recorded_turns)
    return _dependent_replies(affected, collector)


def _check_collected_records(plan):
    collector, item = plan.collector, plan.item
    # RESTRICT is retained on models. The explicit, confirmed plan includes the
    # dependent import records and evidence before resolving those restrictions.
    for model, objects in collector.data.items():
        collector.clear_restricted_objects_from_set(model, objects)
    restricted = [
        obj
        for fields in collector.restricted_objects.values()
        for objects in fields.values()
        for obj in objects
    ]
    if restricted:
        raise CaseDeletionBlocked(
            "Related material could not be included safely. "
            "Ask an operator to review its source links."
        )
    for model, objects in collector.data.items():
        if any(
            outside_case(rows, item.case_id)
            for rows in collected_querysets(model, objects, collector.using)
        ):
            raise CaseDeletionBlocked(CASE_CONFLICT)


def _inventory(plan, byte_limit, *, conversation_pair):
    item, collector = plan.item, plan.collector
    roots, batches, call_batches, removed_contexts, message_ids = evidence_roots(plan)
    generations = affected_trips(plan, roots)
    empty_match_groups, surviving_matches = message_matches(plan, message_ids)
    daily_reports, groupings = conversation_reports(
        item, message_ids, conversation_pair
    )
    sessions = ConversationSession.objects.filter(
        Q(members__message_id__in=message_ids)
        | Q(grouping__in=groupings)
        | Q(
            members__message_id__in=[pk for pk, _ in plan.message_source_updates],
            members__context_id_snapshot__in=removed_contexts.values("pk"),
        )
    ).distinct()
    if sessions.exclude(case_id=item.case_id).exists():
        raise CaseDeletionBlocked(CASE_CONFLICT)
    session_ids = {
        str(pk) for pk in bounded_rows(sessions.values_list("pk", flat=True), collector)
    }
    runs = _analysis_runs(
        item.case_id,
        {
            (root_kind, str(obj.pk))
            for root_kind, objects in roots.items()
            for obj in objects
        },
        {
            str(pk)
            for pk in bounded_rows(generations.values_list("pk", flat=True), collector)
        },
        session_ids,
        collector,
    )
    plan.analysis_count = runs.count()
    marked_evidence = _marked_evidence(roots, generations)
    downstream = _affected_chats(
        plan, roots, message_ids, marked_evidence, runs, session_ids
    )

    def collect_query(rows):
        collector.collect(
            bounded_rows(deletion_records(rows), collector), fail_on_restricted=False
        )

    try:
        for objects in roots.values():
            if objects:
                collector.collect(objects, fail_on_restricted=False)
        collect_imports(
            plan, batches, call_batches, removed_contexts, message_ids, collect_query
        )
        collect_query(runs)
        collect_query(downstream)
        collect_query(
            EvidenceChat.objects.filter(
                pk__in=downstream.filter(ordinal=1).values("chat_id")
            ),
        )
        collect_query(generations)
        collect_query(daily_reports)
        collect_query(empty_match_groups)
        if message_ids or plan.message_source_updates:
            # Include every member of each affected session in the reviewed
            # inventory. An individual source deletion cannot shorten a session.
            individual_sessions = sessions.exclude(grouping__in=groupings)
            collect_query(
                ConversationSessionMember.objects.filter(
                    session__in=individual_sessions
                )
            )
            collect_query(individual_sessions)
            collect_query(groupings)
        # Evidence kinds have separate tables, so these targets use typed UUIDs.
        # Collect before the scope checks to detect inconsistent case links.
        collect_query(ImportantItem.objects.filter(marked_evidence))
    except ProtectedError:
        plan.blocker = (
            "Related material has a protected relationship. "
            "Ask an operator to review it."
        )
        return plan
    _check_collected_records(plan)

    return build_inventory(plan, roots, runs, surviving_matches, byte_limit)


@transaction.atomic
def execute_deletion(plan, actor):
    """Remove the reviewed inventory and invalidate affected trip preparation."""
    from core.case_search.index_hooks import delete_with_search_updates

    if plan.blocker or plan.collector is None or not actor.is_superuser:
        raise PermissionDenied
    case = get_case(actor, plan.item.case_id, lock=True)
    selected_count = len(plan.items)
    target = (
        f"{plan.item._meta.object_name}/{plan.item.pk}"
        if selected_count == 1
        else f"Case/{case.pk}"
    )
    DeletionReview.objects.filter(case=case).delete()
    ConversationDeletion.objects.filter(
        case=case, status=ConversationDeletion.Status.REVIEW
    ).update(status=ConversationDeletion.Status.FAILED, entries=[], notice=CHANGED)
    ConversationDeletion.objects.filter(
        case=case, status=ConversationDeletion.Status.DELETING
    ).update(entries=[])
    removes_messages = KINDS["text-message"] in plan.collector.data
    deleted_count, _ = delete_with_search_updates(plan.collector)
    if plan.message_source_updates:
        CommunicationContext.objects.bulk_update(
            [
                CommunicationContext(pk=context_id, primary_message_id=message_id)
                for message_id, context_id in plan.message_source_updates
            ],
            ["primary_message"],
            batch_size=500,
        )
    if plan.clear_source_descriptions:
        KINDS["text-message"].objects.filter(
            case=case, pk__in=plan.clear_source_descriptions
        ).update(source_description="")
    if plan.refresh_message_ids:
        from core.case_search.indexing import add_sources

        add_sources(case.pk, "message", plan.refresh_message_ids)
    if plan.affected_vehicle_ids:
        from geo.trip_processing import invalidate_vehicle_trips

        invalidate_vehicle_trips(actor, case, plan.affected_vehicle_ids)
    if removes_messages or plan.kind in {"document", "text-message"}:
        from phone.daily_tasks import wake_case_daily_analysis

        wake_case_daily_analysis(case.pk)
    transaction.on_commit(
        partial(
            logger.info,
            "event=evidence_deleted case_id=%s target=%s "
            "selected_count=%s deleted_count=%s",
            case.pk,
            target,
            selected_count,
            deleted_count,
        )
    )


def get_deletion_target(actor, case_id, kind, evidence_id, *, lock=False):
    case = get_case(actor, case_id, lock=lock)
    if not actor.is_superuser:
        raise PermissionDenied("Only superusers can permanently delete evidence.")
    rows = deletion_records(scoped_evidence(case, kind), "title")
    if lock:
        rows = rows.select_for_update(of=("self",))
    try:
        return case, rows.get(pk=evidence_id)
    except KINDS[kind].DoesNotExist, ValueError:
        raise Http404("Evidence not found.") from None
