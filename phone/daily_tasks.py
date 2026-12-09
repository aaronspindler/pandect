"""Reconcile changed direct conversations and deliver bounded daily reports."""

import logging
from functools import partial
from hashlib import sha256

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404
from django.utils import timezone

from cases.models import Case
from cases.permissions import get_case_for_verified_user
from core.analysis.errors import ERROR_MESSAGES, AnalysisError
from core.analysis.execution import validate_case_execution_grant
from core.analysis.gateway import GatewayClient
from core.analysis.sources import Source
from core.evidence.source_clocks import message_recorded_days
from core.task_delivery import TaskDelivery, TaskStatus, task
from core.tasks import ANALYSIS_QUEUE
from phone.analysis.daily import analyze_day, daily_message_limit
from phone.daily_conversations import (
    DAILY_OPERATION,
    DELIVERING,
    DELIVERY_LEASE,
    daily_configuration,
    daily_messages,
    daily_pair,
    daily_route,
    daily_timeline,
    daily_zone,
    day_selection,
)
from phone.grouping_models import ConversationPairRevision, DailyConversationReport

logger = logging.getLogger("core.background.daily_reports")
Status = DailyConversationReport.Status
DAYS_PER_STEP = 16
DELIVERIES_PER_CASE = 2
REPORT_ERROR_CODES = ERROR_MESSAGES.keys() | {
    "daily_sources_changed",
    "processing_cancelled",
    "processing_failed",
}


@transaction.atomic
def wake_case_daily_analysis(case_id):
    case = Case.objects.select_for_update().filter(pk=case_id).first()
    if case and daily_route(case):
        _enqueue_case(case)


def _enqueue_case(case, *, run_after=None):
    args = [str(case.pk)]
    deliveries = TaskDelivery.objects.filter(
        task_path=prepare_daily_reports.module_path,
        status=TaskStatus.READY,
        args_kwargs={"args": args, "kwargs": {}},
    )
    if run_after is None:
        if not deliveries.ready().exists():
            prepare_daily_reports.enqueue(*args)
    elif not deliveries.filter(
        run_after__gt=timezone.now(), run_after__lte=run_after
    ).exists():
        prepare_daily_reports.using(run_after=run_after).enqueue(*args)


def _watch_deliveries(case, reports):
    oldest = (
        reports.filter(status__in=DELIVERING)
        .order_by("updated_at")
        .values_list("updated_at", flat=True)
        .first()
    )
    if oldest:
        _enqueue_case(case, run_after=oldest + DELIVERY_LEASE)


def _retain_day(case, pair, configuration, day, selection):
    reports = DailyConversationReport.objects.filter(case=case, pair=pair, day=day)
    if selection is None:
        # The overview derives coverage from the active rows. No inference or
        # retained report is needed for a day outside the configured bounds.
        reports.filter(current=True).update(current=False)
        return
    digest, sources = selection
    reports.filter(current=True).exclude(
        configuration=configuration, digest=digest
    ).update(current=False)
    report, created = DailyConversationReport.objects.get_or_create(
        case=case,
        pair=pair,
        day=day,
        configuration=configuration,
        digest=digest,
        defaults={
            "source_count": len(sources),
            "source_ids": sources,
            "status": Status.PENDING,
        },
    )
    if not created and not report.current:
        report.current = True
        if report.status == Status.QUEUED:
            report.status = Status.PENDING
        report.save(update_fields=["current", "status", "updated_at"])
    return report


def _prepare_pair(case, pair, configuration, checkpoint):
    timeline = daily_timeline(case, pair.first_person_id, pair.second_person_id)
    cursor = pair.daily_cursor
    reports = pair.daily_reports.filter(case=case, current=True)
    if pair.daily_revision != pair.revision or pair.daily_configuration != checkpoint:
        cursor = None
        pair.daily_revision = pair.revision
        pair.daily_configuration = checkpoint
        reports.exclude(configuration=configuration).update(current=False)
    remaining = message_recorded_days(
        timeline, case, tzinfo=daily_zone(case), after=cursor, limit=DAYS_PER_STEP + 1
    )
    days = remaining[:DAYS_PER_STEP]
    pair.daily_complete = len(remaining) <= DAYS_PER_STEP
    pair.daily_cursor = None if pair.daily_complete else days[-1]
    # Retire dates that lost all messages in this part of the timeline.
    if cursor is not None:
        reports = reports.filter(day__gt=cursor)
    if pair.daily_cursor is not None:
        reports = reports.filter(day__lte=pair.daily_cursor)
    reports.exclude(day__in=days).update(current=False)
    for day in days:
        _retain_day(
            case,
            pair,
            configuration,
            day,
            day_selection(daily_messages(case, timeline, day)),
        )
    pair.save(
        update_fields=[
            "daily_revision",
            "daily_configuration",
            "daily_complete",
            "daily_cursor",
        ]
    )


@task(log_target=("Case", "case_id"))
@transaction.atomic
def prepare_daily_reports(case_id):
    case = Case.objects.select_for_update().filter(pk=case_id).first()
    if not case or not (route := daily_route(case)):
        return
    try:
        get_case_for_verified_user(case.owner_id, case_id, edit=True)
    except PermissionDenied, Http404:
        return
    configuration = daily_configuration(case)
    checkpoint = f"{configuration}:{daily_message_limit()}"
    reports = DailyConversationReport.objects.filter(
        case=case, current=True, configuration=configuration
    )
    active = DailyConversationReport.objects.filter(case=case).filter(
        Q(status=Status.RUNNING)
        | Q(status=Status.QUEUED, current=True, configuration=configuration)
    )
    active.filter(
        updated_at__lte=timezone.now() - DELIVERY_LEASE,
    ).update(status=Status.FAILED, result={"reason": "delivery_interrupted"})
    slots = DELIVERIES_PER_CASE - active.count()
    if slots <= 0:
        _watch_deliveries(case, active)
        return
    pending = reports.filter(status=Status.PENDING)
    if not pending.exists():
        pair = (
            ConversationPairRevision.objects.select_for_update()
            .filter(case=case)
            .exclude(first_person_id=F("second_person_id"))
            .filter(
                Q(daily_revision__isnull=True)
                | ~Q(daily_revision=F("revision"))
                | ~Q(daily_configuration=checkpoint)
                | Q(daily_complete=False)
            )
            .order_by("pk")
            .first()
        )
        if pair is None:
            _watch_deliveries(case, active)
            return
        _prepare_pair(case, pair, configuration, checkpoint)
    execution, grant = route
    for report in pending.order_by("day", "pk")[:slots]:
        report.status = Status.QUEUED
        report.execution = execution
        report.attempt += 1
        report.save(update_fields=["status", "execution", "attempt", "updated_at"])
        generate_daily_report.enqueue(str(report.pk), report.attempt, grant)
        slots -= 1
    if slots:
        _enqueue_case(case)
    _watch_deliveries(case, active)


def _authorize(case_id, owner_id, report, attempt, grant, revision, *, lock=False):
    case = get_case_for_verified_user(owner_id, case_id, edit=True, lock=lock)
    if case.owner_id != owner_id or daily_configuration(case) != report.configuration:
        raise AnalysisError("execution_changed")
    if report.source_count > daily_message_limit():
        raise AnalysisError("daily_sources_changed")
    route = daily_route(case)
    if not route or route[0] != report.execution:
        raise AnalysisError("execution_changed")
    validate_case_execution_grant(case, DAILY_OPERATION, report.execution, grant)
    if not DailyConversationReport.objects.filter(
        pk=report.pk,
        case=case,
        current=True,
        status=Status.RUNNING,
        attempt=attempt,
    ).exists():
        raise AnalysisError("processing_cancelled")
    pairs = ConversationPairRevision.objects.filter(pk=report.pair_id, case=case)
    if lock:
        pairs = pairs.select_for_update()
    if pairs.values_list("revision", flat=True).first() != revision:
        raise AnalysisError("daily_sources_changed")
    return case


@transaction.atomic
def _claim(report_id, attempt):
    case_id = (
        DailyConversationReport.objects.filter(pk=report_id)
        .values_list("case_id", flat=True)
        .first()
    )
    case = (
        Case.objects.select_for_update().filter(pk=case_id).first() if case_id else None
    )
    if case is None:
        return None
    report = (
        DailyConversationReport.objects.select_related("pair")
        .filter(
            pk=report_id,
            case=case,
            pair__case=case,
            status=Status.QUEUED,
            attempt=attempt,
            current=True,
        )
        .first()
    )
    if not report:
        return None
    report.status = Status.RUNNING
    report.save(update_fields=["status", "updated_at"])
    return case, report


@task(queue_name=ANALYSIS_QUEUE, log_target=("DailyConversationReport", "report_id"))
def generate_daily_report(report_id, attempt, grant):
    claimed = _claim(report_id, attempt)
    if not claimed:
        return
    initial_case, report = claimed
    pair = report.pair

    def authorize(*, lock=False):
        return _authorize(
            initial_case.pk,
            initial_case.owner_id,
            report,
            attempt,
            grant,
            pair.revision,
            lock=lock,
        )

    status = Status.FAILED
    exception_type = "-"
    try:
        case = authorize()
        timeline = daily_timeline(case, pair.first_person_id, pair.second_person_id)
        messages = daily_messages(case, timeline, report.day)
        if day_selection(messages) != (report.digest, report.source_ids):
            raise AnalysisError("daily_sources_changed")
        originals = list(messages.filter(pk__in=report.source_ids))
        if len(originals) != len(report.source_ids) or any(
            sha256(message.original_bytes()).hexdigest() != message.sha256
            for message in originals
        ):
            raise AnalysisError("source_changed")
        result = analyze_day(
            [Source(str(message.pk), "text-message", message) for message in originals],
            infer=GatewayClient(None, authorize, daily_report=report).infer,
        )
        published_status = (
            Status.COMPLETE if result["outcome"] == "complete" else Status.INSUFFICIENT
        )
        with transaction.atomic():
            authorize(lock=True)
            _finish(initial_case, report, attempt, published_status, result)
        return
    except PermissionDenied, Http404:
        result = {"reason": "access_removed"}
        status = Status.PENDING
    except AnalysisError as error:
        result = {"reason": error.code}
        if error.code in {
            "execution_changed",
            "daily_sources_changed",
            "external_processing_not_approved",
            "external_processing_disabled",
            "processing_cancelled",
        }:
            status = Status.PENDING
    except Exception as error:
        name = type(error).__name__
        exception_type = name[:80] if name.isidentifier() else "Exception"
        result = {"reason": "processing_failed"}
    with transaction.atomic():
        Case.objects.select_for_update().filter(pk=initial_case.pk).first()
        _finish(
            initial_case, report, attempt, status, result, exception_type=exception_type
        )


def _finish(case, report, attempt, status, result, *, exception_type="-"):
    reason = result.get("reason")
    sources_changed = reason == "daily_sources_changed"
    changes = {"current": False} if sources_changed else {}
    if DailyConversationReport.objects.filter(
        case=case,
        pk=report.pk,
        status=Status.RUNNING,
        attempt=attempt,
    ).update(status=status, result=result, updated_at=timezone.now(), **changes):
        error_code = (
            reason if isinstance(reason, str) and reason in REPORT_ERROR_CODES else "-"
        )
        transaction.on_commit(
            partial(
                logger.warning if status == Status.FAILED else logger.info,
                "Daily report event=outcome target=DailyConversationReport/%s "
                "status=%s error_code=%s exception_type=%s",
                report.pk,
                status,
                error_code,
                exception_type,
            )
        )
        if sources_changed:
            ConversationPairRevision.objects.filter(
                case=case, pk=report.pair_id
            ).update(daily_complete=False, daily_cursor=None)
        wake_case_daily_analysis(case.pk)


@transaction.atomic
def retry_daily_analysis(actor, case_id, first, second, day):
    case = get_case_for_verified_user(actor.pk, case_id, edit=True, lock=True)
    if not daily_route(case):
        raise AnalysisError("original_route_unavailable")
    pair = (
        daily_pair(case, first, second)
        .exclude(first_person_id=F("second_person_id"))
        .first()
    )
    if not pair:
        raise Http404
    report = DailyConversationReport.objects.filter(
        case=case,
        pair=pair,
        configuration=daily_configuration(case),
        day=day,
        current=True,
    ).first()
    selection = day_selection(
        daily_messages(case, daily_timeline(case, first, second), day)
    )
    if selection is None:
        return False
    if not selection[1]:
        raise Http404
    if not report or report.digest != selection[0]:
        return False
    if report.status != Status.FAILED and not (
        report.status in DELIVERING
        and report.updated_at < timezone.now() - DELIVERY_LEASE
    ):
        return False
    report.status = Status.PENDING
    report.save(update_fields=["status", "updated_at"])
    _enqueue_case(case)
    return True
