"""Prepare automatic message analysis for retained history and later imports."""

import json
from datetime import timedelta
from uuid import uuid5

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, TextField
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, JSONObject, Length
from django.http import Http404
from django.utils import timezone

from cases.models import Case
from cases.permissions import require_verified_email
from core.analysis.bulk import retained_cursor_time, save_source_cursor
from core.analysis.errors import AnalysisError, error_message
from core.analysis.execution import case_grant_revision, selected_ai_executions
from core.analysis.operations import get_operation
from core.analysis.services import start_run
from core.analysis.tasks import prepare_case_analysis, process_analysis
from core.evidence.queries import scoped_evidence
from core.models import AnalysisRun, CaseAnalysisBatch
from core.task_delivery import TaskDelivery, TaskStatus, task
from core.tasks import ANALYSIS_QUEUE

OPERATION = "message_leads"
CASES_PER_STEP = 25
MESSAGES_PER_STEP = 10
DELIVERY_LEASE = timedelta(hours=2)


def _scope(case):
    execution = selected_ai_executions(case, OPERATION, {}).get("gateway")
    if not execution:
        return None
    return {
        "type": OPERATION,
        "analysis_version": 2,
        "method_version": get_operation(OPERATION).version,
        "executions": {OPERATION: execution},
        "external_grants": {OPERATION: case_grant_revision(case, OPERATION, execution)},
    }


def _messages(case, scope, batch):
    messages = scoped_evidence(case, "text-message").filter(
        is_archived=False, voice_note__isnull=True
    )
    if batch and batch.source_cursor:
        created_at = retained_cursor_time(batch)
        messages = messages.filter(created_at__gte=created_at).exclude(
            created_at=created_at,
            pk__lte=batch.source_cursor,
        )
    runs = _focus_runs(case, scope["method_version"]).filter(
        parameters__contains=JSONObject(
            focus_message=Cast(OuterRef("pk"), TextField())
        ),
    )
    covered = runs.filter(_covered(scope))
    if batch:
        # A rewind can count earlier work in this batch without queuing it again.
        covered = covered.exclude(batch=batch)
        messages = messages.annotate(attempted=Exists(runs.filter(batch=batch)))
    return messages.filter(~Exists(covered)).order_by("created_at", "pk")


@transaction.atomic
def wake_message_lead_scan(case_id, *, added_message=None, published_import=None):
    """Reopen the case's durable cursor whenever new work becomes eligible."""
    case = (
        Case.objects.select_for_update(of=("self",))
        .select_related("owner")
        .filter(
            pk=case_id,
            external_ai_enabled=True,
            automatic_message_leads_enabled=True,
            owner__is_active=True,
        )
        .first()
    )
    if case is None or not (scope := _scope(case)):
        return
    try:
        require_verified_email(case.owner)
    except PermissionDenied:
        return
    submission_id = uuid5(case.pk, json.dumps(scope, sort_keys=True))
    batch = CaseAnalysisBatch.objects.filter(
        case=case, requested_by=case.owner, submission_id=submission_id
    ).first()
    if batch and batch.source_cursor and (added_message or published_import):
        if published_import:
            from core.analysis.import_checks import imported_sources

            _, added = imported_sources(case, published_import)
        else:
            added = scoped_evidence(case, "text-message").filter(pk=added_message)
        cursor_time = retained_cursor_time(batch)
        rewind = (
            added.filter(created_at__lte=cursor_time)
            .exclude(
                created_at=cursor_time,
                pk__gt=batch.source_cursor,
            )
            .exists()
        )
    else:
        rewind = False
    if rewind:
        # Restoring a source or committing an earlier timestamp can place it
        # behind the durable cursor. Finished or outstanding focuses are reused.
        batch.source_cursor = None
        batch.source_checkpoint = None
        batch.processed_sources = batch.unavailable_sources = 0
        batch.preparation_errors = []
        batch.save(
            update_fields=(
                "source_cursor",
                "source_checkpoint",
                "processed_sources",
                "unavailable_sources",
                "preparation_errors",
            )
        )
    if not _messages(case, scope, batch).exists():
        if batch and batch.runs.filter(status__in=("queued", "running")).exists():
            monitor_message_lead_batch(batch.pk)
        return
    if batch is None:
        batch = CaseAnalysisBatch.objects.create(
            case=case,
            requested_by=case.owner,
            submission_id=submission_id,
            scope=scope,
            source_kind="text-message",
        )
    elif batch.status != CaseAnalysisBatch.Status.QUEUED:
        # Unchanged failed preparation is retried deliberately from Processing.
        if batch.status == CaseAnalysisBatch.Status.FAILED and batch.error_code not in {
            "access_removed",
            "execution_changed",
            "external_processing_not_approved",
            "external_processing_disabled",
        }:
            return
        batch.status = CaseAnalysisBatch.Status.QUEUED
        batch.error_code = ""
        batch.save(update_fields=("status", "error_code"))
    _ensure_delivery(prepare_case_analysis, batch.pk)
    monitor_message_lead_batch(batch.pk)


def _ensure_delivery(definition, pk):
    args = [str(pk)]
    if not TaskDelivery.objects.filter(
        task_path=definition.module_path,
        args_kwargs={"args": args, "kwargs": {}},
        status=TaskStatus.READY,
    ).exists():
        definition.enqueue(*args)


def monitor_message_lead_batch(batch_id):
    """Keep one delayed progress check while the caller holds the case lock."""
    _ensure_delivery(
        check_message_lead_progress.using(run_after=timezone.now() + DELIVERY_LEASE),
        batch_id,
    )


@task(atomic_dispatch=True, log_target=("CaseAnalysisBatch", "batch_id"))
@transaction.atomic
def check_message_lead_progress(batch_id):
    """Wake interrupted preparation and fence stalled model attempts before retry."""
    from core.analysis.retries import retry_run

    case_id = (
        CaseAnalysisBatch.objects.filter(pk=batch_id, scope__type=OPERATION)
        .values_list("case_id", flat=True)
        .first()
    )
    if not case_id:
        return
    case = (
        Case.objects.select_for_update(of=("self",))
        .select_related("owner")
        .filter(pk=case_id)
        .first()
    )
    if case is None:
        return  # A case can be deleted between the lookup and acquiring its lock.
    batch = (
        CaseAnalysisBatch.objects.select_for_update()
        .filter(pk=batch_id, case=case)
        .first()
    )
    if (
        not batch
        or not case.automatic_message_leads_enabled
        or not case.owner.is_active
        or case.owner_id != batch.requested_by_id
    ):
        return
    try:
        require_verified_email(case.owner)
    except PermissionDenied:
        return
    scope = _scope(case)
    if not scope:
        return
    preparing = batch.status == CaseAnalysisBatch.Status.QUEUED and scope == batch.scope
    if preparing:
        _ensure_delivery(prepare_case_analysis, batch.pk)
    # A manual retry can carry the current grant while retaining its older batch.
    active = batch.runs.filter(
        _active_under_grant(scope), case=case, operation=OPERATION
    )
    cutoff = timezone.now() - DELIVERY_LEASE
    # A worker can disappear between claiming the outbox record and claiming the run.
    abandoned = (
        TaskDelivery.objects.filter(
            task_path=process_analysis.module_path,
            status=TaskStatus.RUNNING,
            started_at__lt=cutoff,
        )
        .alias(run_key=KT("args_kwargs__args__0"))
        .filter(run_key=Cast(OuterRef("pk"), TextField()))
    )
    stalled = active.filter(
        Q(status="running", started_at__lt=cutoff)
        | (Q(status="queued") & Exists(abandoned))
    )
    for run in (
        stalled.select_related("previous_run")
        .select_for_update(of=("self",))
        .order_by("started_at", "pk")[:MESSAGES_PER_STEP]
    ):
        if run.status == "queued":
            _ensure_delivery(process_analysis.using(queue_name=ANALYSIS_QUEUE), run.pk)
            continue
        run.status = AnalysisRun.Status.FAILED
        run.error_code = "message_lead_interrupted"
        run.finished_at = timezone.now()
        run.save(update_fields=("status", "error_code", "finished_at"))
        # A replacement prepared under a new grant starts that batch's attempt
        # chain. Retries within the same batch do not get another automatic retry.
        if run.previous_run is None or run.previous_run.batch_id != batch.pk:
            try:
                retry_run(
                    case.owner,
                    case,
                    run,
                    submission_id=uuid5(run.pk, "interrupted"),
                    require_retained_inputs=True,
                )
            except AnalysisError, Http404, ValidationError:
                pass  # The original failed attempt remains visible in Processing.
    if preparing or active.exists():
        monitor_message_lead_batch(batch.pk)


@task(atomic_dispatch=True, log_target=("Case", "case_id"))
def start_message_lead_case(case_id):
    wake_message_lead_scan(case_id)


@task(atomic_dispatch=True)
def discover_message_lead_cases(after=None):
    """Commit the next page and independent case handoffs with this delivery."""
    if settings.PANDECT_AIRGAP:
        return
    cases = Case.objects.filter(
        external_ai_enabled=True, automatic_message_leads_enabled=True
    )
    if after:
        cases = cases.filter(pk__gt=after)
    ids = list(cases.order_by("pk").values_list("pk", flat=True)[: CASES_PER_STEP + 1])
    for case_id in ids[:CASES_PER_STEP]:
        start_message_lead_case.enqueue(str(case_id))
    if len(ids) > CASES_PER_STEP:
        discover_message_lead_cases.enqueue(str(ids[CASES_PER_STEP - 1]))


def _focus_runs(case, version):
    return AnalysisRun.objects.filter(
        case=case,
        operation=OPERATION,
        method_version=version,
    )


def _active_under_grant(scope):
    return Q(
        status__in=("queued", "running"),
        parameters__contains={
            "_execution": scope["executions"][OPERATION],
            "_external_approval": {"revision": scope["external_grants"][OPERATION]},
        },
    )


def _covered(scope):
    # Approval can fence an in-flight request, but completed analysis stays valid.
    return Q(result__case_id=F("case_id")) | _active_under_grant(scope)


def current_message_lead(case, prior):
    """An old retry link can race reapproval or another investigator's retry."""
    focus_id = prior.parameters.get("focus_message")
    if scope := _scope(case):
        eligible = _active_under_grant(scope)
        if prior.status == AnalysisRun.Status.FAILED:
            eligible |= Q(
                Q(created_at__gt=prior.created_at)
                | Q(created_at=prior.created_at, pk__gt=prior.pk),
                result__case_id=case.pk,
            )
        return (
            _focus_runs(case, prior.method_version)
            .filter(eligible, parameters__contains={"focus_message": focus_id})
            .exclude(pk=prior.pk)
            .first()
        )
    return None


def active_message_lead_focus(case, run):
    focus_id = run.parameters.get("focus_message")
    for source in run.inputs:
        if source["kind"] == "text-message" and source["evidence_id"] == focus_id:
            return scoped_evidence(case, "text-message").filter(
                pk=focus_id, sha256=source["sha256"], is_archived=False
            )
    return scoped_evidence(case, "text-message").none()


def _record_unavailable(batch, message, reason):
    batch.unavailable_sources += 1
    if len(batch.preparation_errors) < 100:
        batch.preparation_errors.append(
            {
                "kind": "text-message",
                "evidence_id": str(message.pk),
                "operation": OPERATION,
                "message": reason,
            }
        )


def _queue_focus(batch, case, message):
    from phone.analysis.lead_candidates import select_message_lead_sources
    from phone.analysis.message_leads import MAX_CHARACTERS

    if message.attempted:
        return
    if not message.body_length or message.body_length > MAX_CHARACTERS:
        _record_unavailable(
            batch,
            message,
            "The message has no text."
            if not message.body_length
            else error_message("model_content_limit"),
        )
        return
    try:
        choices, parameters = select_message_lead_sources(case, message)
        previous = (
            _focus_runs(case, batch.scope["method_version"])
            .filter(
                parameters__contains={"focus_message": str(message.pk)},
                status__in=("failed", "queued", "running"),
            )
            .first()
        )
        _, created = start_run(
            batch.requested_by,
            case.pk,
            OPERATION,
            choices,
            parameters=parameters | {"backend": "gateway"},
            submission_id=uuid5(batch.pk, str(message.pk)),
            previous_run=previous,
            batch=batch,
            approved_execution=batch.scope["executions"][OPERATION],
            prepared=True,
            external_grant_revision=batch.scope["external_grants"][OPERATION],
        )
    except (AnalysisError, ValidationError, Http404) as error:
        _record_unavailable(
            batch,
            message,
            error_message(
                error.code if isinstance(error, AnalysisError) else "source_unavailable"
            ),
        )
    else:
        batch.queued_runs += created


def prepare_message_lead_step(batch, case):
    """The caller holds the case and batch locks until cursor and dispatch commit."""
    if (
        not case.automatic_message_leads_enabled
        or case.owner_id != batch.requested_by_id
        or _scope(case) != batch.scope
    ):
        raise AnalysisError("execution_changed")
    rows = list(
        _messages(case, batch.scope, batch)
        .only(
            "pk",
            "case_id",
            "created_at",
            "is_archived",
            "sender_id",
            "recipient_id",
            "group_source_id",
            "occurred_at",
        )
        .annotate(body_length=Length("body"))[: MESSAGES_PER_STEP + 1]
    )
    for message in rows[:MESSAGES_PER_STEP]:
        _queue_focus(batch, case, message)
        batch.processed_sources += 1
        save_source_cursor(batch, message, "created_at")
    return len(rows) > MESSAGES_PER_STEP
