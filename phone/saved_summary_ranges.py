"""Bounded summary requests pinned to ordinal ranges of a published session."""

from uuid import UUID, uuid5

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import (
    Case,
    F,
    OuterRef,
    Q,
    Subquery,
    TextField,
    UUIDField,
    Value,
    When,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Length
from django.http import Http404
from django.urls import reverse

from core.analysis.errors import AnalysisError
from core.analysis.execution import case_execution_grants
from core.analysis.manual import start_available_run
from core.analysis.operations import get_operation
from core.analysis.presentation import participant_text
from core.models import AnalysisRun
from people.models import Person
from phone.analysis.ai import SUMMARY_CHUNK_CHARACTERS
from phone.saved_sessions import valid_sessions

OPERATION = "session_summaries"
RANGE_KEY = "_saved_session_range"


def summary_members(session, case):
    """Fetch at most one range's character budget per original."""
    return (
        session.members.filter(case=case)
        .alias(characters=Length("message__body"))
        .annotate(
            summary_text=Case(
                When(characters__lte=SUMMARY_CHUNK_CHARACTERS, then="message__body"),
                output_field=TextField(),
            )
        )
        .order_by("ordinal")
        .values_list("ordinal", "message_id", "summary_text", "message__is_archived")
    )


def summary_gap(body, archived):
    if archived:
        return "Archived"
    if body is None:
        return "Message exceeds the summary limit"
    if not body.strip():
        return "No text to summarize"
    return ""


def checked_session_range(case, run, sources):
    scope = run.parameters.get(RANGE_KEY)
    if not isinstance(scope, dict):
        raise AnalysisError("source_changed")
    try:
        session_id = UUID(scope["session"])
        first, last = scope["first"], scope["last"]
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise AnalysisError("source_changed") from exc
    if (
        type(first) is not int
        or type(last) is not int
        or first < 1
        or last - first + 1 != len(sources)
        or not sources
        or len(sources) > settings.PANDECT_ANALYSIS_MAX_SOURCES
    ):
        raise AnalysisError("source_changed")
    if run.parameters.get("_search_generation") == "conversations":
        from core.case_search.parents import active_sessions

        sessions = active_sessions(case)
    else:
        sessions = valid_sessions(case)
    session = (
        sessions.filter(pk=session_id, message_count__gte=last)
        .select_related("grouping")
        .first()
    )
    if session is None:
        raise AnalysisError("source_unavailable")
    members = (
        session.members.filter(
            case=case,
            ordinal__range=(first, last),
        )
        .order_by("ordinal")
        .values_list("message_id", "sha256")
    )
    if any(
        s.kind != "text-message" or s.derived_result_id is not None for s in sources
    ) or list(members) != [(s.item.pk, s.item.sha256) for s in sources]:
        raise AnalysisError("source_changed")
    return session


def range_instance_url(case, run, sources):
    from phone.conversation_instances import instance_url

    try:
        session = checked_session_range(case, run, sources)
    except AnalysisError:
        return ""
    group = session.grouping
    return instance_url(
        case, (group.first_person_id, group.second_person_id), session.pk
    )


def _matching_session(session):
    group = session.grouping
    return Q(
        grouping__first_person_id=group.first_person_id,
        grouping__second_person_id=group.second_person_id,
        membership_digest=session.membership_digest,
        message_count=session.message_count,
    )


def _session_aliases(case):
    return (
        valid_sessions(case)
        .annotate(key=Cast("pk", output_field=TextField()))
        .order_by()
    )


def _range_reports(case):
    return AnalysisRun.objects.alias(
        session_key=KT("parameters___saved_session_range__session")
    ).filter(case=case, operation=OPERATION)


def session_reports(case, session):
    return _range_reports(case).filter(
        session_key__in=_session_aliases(case)
        .filter(_matching_session(session))
        .values("key")
    )


def _reserved_ordinals(case, session, first, last, executions):
    """Reserve individual originals across overlapping completed or pending runs."""
    reports = (
        session_reports(case, session)
        .filter(
            Q(
                status="complete",
                result__case=case,
                result__data__metrics__range_covered=True,
            )
            | Q(
                status__in=("running", "queued"),
                method_version=get_operation(OPERATION).version,
            ),
            parameters___saved_session_range__first__lte=last,
            parameters___saved_session_range__last__gte=first,
        )
        .values_list("status", "parameters")
    )
    grants = case_execution_grants(case, OPERATION, executions.get("gateway"))
    reserved = {key: set() for key in executions}
    for status, parameters in reports.iterator(chunk_size=50):
        if (
            status != "complete"
            and parameters.get("_search_generation") == "conversations"
        ):
            continue
        route = parameters.get("backend")
        if route not in executions or parameters.get("_execution") != executions[route]:
            continue
        if (
            status != "complete"
            and route == "gateway"
            and parameters.get("_external_approval", {}).get("revision") not in grants
        ):
            continue
        scope = parameters[RANGE_KEY]
        reserved[route].update(
            range(max(first, scope["first"]), min(last, scope["last"]) + 1)
        )
    return reserved


def prepare_summary_range(batch, case, instance, executions):
    """Prepare one range and commit its cursor in the batch's existing transaction."""
    session = instance["saved_session"]
    cursor = batch.source_checkpoint or {}
    first = cursor["next_ordinal"] if cursor.get("session") == str(session.pk) else 1
    limit = min(
        session.message_count, first + settings.PANDECT_ANALYSIS_MAX_SOURCES - 1
    )
    reserved = _reserved_ordinals(case, session, first, limit, executions)
    rows = summary_members(session, case).filter(ordinal__range=(first, limit))
    selected = []
    size = 0
    last = first - 1
    routes = set()
    for ordinal, message_id, body, archived in rows.iterator(chunk_size=16):
        if ordinal != last + 1:
            raise AnalysisError("source_changed")
        needed = {route for route in executions if ordinal not in reserved[route]}
        gap = summary_gap(body, archived)
        characters = len(body) if body is not None else 0
        # Each outbound call covers a contiguous, still missing range on its own route.
        if selected and (
            needed != routes or gap or size + characters > SUMMARY_CHUNK_CHARACTERS
        ):
            break
        last = ordinal
        if not needed:
            continue
        if gap:
            batch.unavailable_sources += 1
            continue
        if not selected:
            first = ordinal
            routes = needed
        selected.append({"kind": "text-message", "id": str(message_id)})
        size += characters
    if last < first:
        raise AnalysisError("source_changed")
    scope = {"session": str(session.pk), "first": first, "last": last}
    for backend in sorted(routes):
        try:
            _, created = start_available_run(
                batch.requested_by,
                case,
                OPERATION,
                selected,
                {"backend": backend, RANGE_KEY: scope}
                | (
                    {
                        "_search_generation": "conversations",
                        "_generation_revision": batch.scope["revision"],
                    }
                    if batch.scope.get("type") == "search_generation"
                    else {}
                ),
                executions[backend],
                external_grant_revision=batch.scope.get("external_grant_revision"),
                submission_id=uuid5(batch.pk, f"{session.pk}:{first}:{last}:{backend}"),
                batch=batch,
            )
            batch.queued_runs += int(created)
        except AnalysisError, ValidationError, Http404:
            batch.unavailable_sources += 1
    if last == session.message_count:
        batch.source_checkpoint = None
        return True
    batch.source_checkpoint = {"session": str(session.pk), "next_ordinal": last + 1}
    return False


def coverage_url(case, session):
    group = session.grouping
    return reverse(
        "phone:session_summary_coverage",
        args=(case.pk, group.first_person_id, group.second_person_id, session.pk),
    )


def attach_range_summaries(case, instances, executions, include_statements):
    """Count the union of completed ranges and attach one attributable preview."""
    sessions = {row["id"]: row["saved_session"] for row in instances}
    choices = []
    visible = Q(pk__in=[])
    for session in sessions.values():
        match = _matching_session(session)
        visible |= match
        choices.append(When(match, then=Value(session.pk)))
    aliases = _session_aliases(case).filter(visible)
    visible_session = (
        aliases.filter(key=OuterRef("session_key"))
        .annotate(selected=Case(*choices, output_field=UUIDField()))
        .values("selected")[:1]
    )
    # Ordered intervals allow coverage to be counted even across retries or a
    # new range size, without pulling original IDs or entire reports into RAM.
    spans = {pk: {key: [0, 0] for key in (None, *executions)} for pk in sessions}
    reports = (
        _range_reports(case)
        .filter(
            session_key__in=aliases.values("key"),
            result__case=case,
            status__in=("complete", "partial"),
        )
        .annotate(
            visible_session=Subquery(visible_session),
            first_ordinal=F("parameters___saved_session_range__first"),
            last_ordinal=F("parameters___saved_session_range__last"),
            covered=F("result__data__metrics__range_covered"),
        )
        .order_by("visible_session", "first_ordinal", "-created_at", "pk")
    )
    cols = [
        "visible_session",
        "first_ordinal",
        "last_ordinal",
        "covered",
        "status",
        "parameters___execution",
    ]
    if include_statements:
        cols.append("result__data__items__0__text")
    previews = {}
    for (
        session_id,
        first,
        last,
        covered,
        status,
        execution,
        *body,
    ) in reports.values_list(*cols).iterator(chunk_size=50):
        if (
            session_id not in sessions
            or type(first) is not int
            or type(last) is not int
            or not 1 <= first <= last <= sessions[session_id].message_count
        ):
            continue
        previews.setdefault(session_id, "")
        if not previews[session_id] and body and isinstance(body[0], str):
            previews[session_id] = body[0]
        if covered is not True or status != "complete":
            continue
        for route, span in spans[session_id].items():
            if route is None or executions[route] == execution:
                end, count = span
                span[:] = [
                    max(end, last),
                    count + max(0, last - max(first - 1, end)),
                ]
    people_ids = {
        person_id
        for session_id, preview in previews.items()
        if preview
        for group in (sessions[session_id].grouping,)
        for person_id in (group.first_person_id, group.second_person_id)
    }
    people = Person.objects.filter(case=case).in_bulk(people_ids)
    for instance in instances:
        session = instance["saved_session"]
        covered = spans[session.pk]
        count = covered[None][1]
        instance["summary_routes"].update(
            route for route in executions if covered[route][1] == session.message_count
        )
        if session.pk in previews and (
            not instance["summary"] or count == session.message_count
        ):
            group = session.grouping
            names = {
                (role, str(pk)): str(people[pk])
                for pk in (group.first_person_id, group.second_person_id)
                if pk in people
                for role in ("sender", "recipient")
            }
            instance["summary"] = {
                "partial": count != session.message_count,
                "preview": participant_text(
                    previews[session.pk], names, operation=OPERATION
                ),
                "report_url": instance["coverage_url"],
                "coverage_label": (
                    f"{count} of {session.message_count} messages covered"
                ),
            }
