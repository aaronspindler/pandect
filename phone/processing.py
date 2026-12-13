"""Conversation reports and private and shared imports on Processing."""

from collections import Counter

from django.core.paginator import Paginator
from django.db.models import Case, Count, F, Q, Value, When

from core.analysis.navigation import ProcessingPage
from core.analysis.processing_sections import (
    COMPLETED_PREVIEW_LIMIT,
    NEEDS_ATTENTION_LIMIT,
    PROCESSED_RUNS,
    WorkSection,
    failure_preview,
    status_counts,
)
from phone.daily_conversations import (
    case_daily_reports,
    daily_configuration,
    daily_enabled,
)
from phone.instagram_imports import investigator_reviews
from phone.models import CallHistoryImport, InstagramReview

ACTIVE_CALL_IMPORTS = (
    CallHistoryImport.Status.PREPARING,
    CallHistoryImport.Status.PUBLISHING,
)
FAILED_CALL_IMPORTS = (
    CallHistoryImport.Status.PREPARE_FAILED,
    CallHistoryImport.Status.PUBLISH_FAILED,
)


CALL_REVIEW = Q(status=CallHistoryImport.Status.REVIEW, document__is_archived=False)
CALL_FAILURE = Q(status__in=FAILED_CALL_IMPORTS, document__is_archived=False)
DAILY_QUEUED = ("pending", "queued")
DAILY_UNFINISHED = (*DAILY_QUEUED, "running")


def current_daily(case):
    return case_daily_reports(case).filter(
        current=True, configuration=daily_configuration(case)
    )


def active_daily(case):
    if not daily_enabled(case):
        return case_daily_reports(case).none()
    return current_daily(case).filter(status__in=DAILY_UNFINISHED)


def case_call_imports(case):
    return CallHistoryImport.objects.filter(
        case=case,
        document__case=case,
        source__case=case,
        source_sha256=F("document__sha256"),
    )


def daily_work(case, history_page):
    def for_display(reports):
        return reports.select_related("pair").defer("source_ids", "result", "execution")

    active_reports = for_display(active_daily(case)).order_by("day", "pk")
    finished_reports = for_display(
        case_daily_reports(case).exclude(status__in=DAILY_UNFINISHED)
    )
    daily_counts = status_counts(finished_reports)
    daily_counts.update(status_counts(active_reports))
    daily_counts["queued"] += daily_counts.pop("pending", 0)
    failed_daily, failure_count = failure_preview(
        for_display(current_daily(case).filter(status="failed")).order_by(
            "-updated_at", "pk"
        )
    )
    completed_reports = finished_reports.filter(status__in=PROCESSED_RUNS).order_by(
        "-updated_at", "pk"
    )
    history_reports = finished_reports.order_by("-updated_at", "pk")
    daily_history = history_page(
        history_reports, ProcessingPage.DAILY, completed=completed_reports
    )
    recent_completed_reports = list(completed_reports[:COMPLETED_PREVIEW_LIMIT])
    return WorkSection(
        {
            "queued": active_reports.filter(status__in=DAILY_QUEUED),
            "running": active_reports.filter(status="running"),
        },
        daily_counts,
        failure_count,
        {
            "daily_history": daily_history,
            "failed_daily": failed_daily,
            "more_failed_daily": failure_count > NEEDS_ATTENTION_LIMIT,
            "completed_reports": recent_completed_reports,
        },
    )


def call_import_work(request, case, history_page):
    call_imports = (
        case_call_imports(case)
        .select_related("document")
        .only(
            "document__title",
            "document__is_archived",
            "source_label",
            "created_at",
            "status",
            "is_running",
        )
    )
    active = call_imports.filter(status__in=ACTIVE_CALL_IMPORTS)
    call_imports_to_review = call_imports.filter(CALL_REVIEW)
    failed_call_imports, failure_count = failure_preview(
        call_imports.filter(CALL_FAILURE)
    )
    call_import_counts = call_imports.aggregate(
        queued=Count("pk", filter=Q(status__in=ACTIVE_CALL_IMPORTS, is_running=False)),
        running=Count("pk", filter=Q(status__in=ACTIVE_CALL_IMPORTS, is_running=True)),
        complete=Count("pk", filter=Q(status=CallHistoryImport.Status.COMPLETED)),
        failed=Count("pk", filter=Q(status__in=FAILED_CALL_IMPORTS)),
        review=Count("pk", filter=CALL_REVIEW),
    )
    reviews = Paginator(call_imports_to_review, 10)
    reviews.count = call_import_counts["review"]
    completed_calls = call_imports.filter(status=CallHistoryImport.Status.COMPLETED)
    call_import_history = history_page(
        call_imports,
        ProcessingPage.CALL_IMPORTS,
        25,
        completed=completed_calls,
        failed=Q(status__in=FAILED_CALL_IMPORTS),
    )
    return WorkSection(
        {
            "queued": active.filter(is_running=False),
            "running": active.filter(is_running=True),
        },
        call_import_counts,
        failure_count,
        {
            "completed_calls": completed_calls[:COMPLETED_PREVIEW_LIMIT],
            "call_reviews": reviews.get_page(
                request.GET.get(ProcessingPage.CALL_REVIEWS)
            ),
            "failed_call_imports": failed_call_imports,
            "more_failed_call_imports": failure_count > NEEDS_ATTENTION_LIMIT,
            "call_import_history": call_import_history,
        },
    )


def private_import_work(case, user, can_edit):
    instagram = (
        investigator_reviews(case, user).annotate(
            stage=Case(
                When(state="queued", interrupted=True, then=Value("failed")),
                default=F("state"),
            )
        )
        if can_edit
        else InstagramReview.objects.none()
    )
    private_counts = status_counts(instagram, "stage") if can_edit else Counter()
    instagram_work = {
        stage: instagram.filter(stage=stage)[:5]
        for stage in ("draft", "queued", "failed", "complete")
        if private_counts[stage]
    }
    return private_counts, instagram_work
