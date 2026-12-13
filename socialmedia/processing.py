"""Show effective scan status and refresh at the earliest deadline."""

from django.db.models import Case, CharField, Q, Value, When
from django.utils import timezone

from core.analysis.navigation import ProcessingPage
from core.analysis.processing_sections import (
    ACTIVE_RUNS,
    COMPLETED_PREVIEW_LIMIT,
    NEEDS_ATTENTION_LIMIT,
    WorkSection,
    active_by_status,
    status_counts,
)
from socialmedia.models import SherlockScan
from socialmedia.sherlock_jobs import (
    ACTIVE_SCAN_STATUSES,
    expired_scans,
    scan_refresh_ms,
)


def case_scans(case):
    return SherlockScan.objects.filter(person__case=case).annotate(
        effective_status=Case(
            When(expired_scans(timezone.now()), then=Value("failed")),
            default="status",
            output_field=CharField(),
        )
    )


def scan_work(case, history_page):
    scans = case_scans(case).select_related("person")
    scan_counts = status_counts(scans, "effective_status")
    scan_deadline = None
    if any(scan_counts.get(status) for status in ACTIVE_SCAN_STATUSES):
        scan_deadline = (
            scans.filter(effective_status__in=ACTIVE_SCAN_STATUSES)
            .order_by("expires_at")
            .values_list("expires_at", flat=True)
            .first()
        )
    refresh_ms = scan_refresh_ms(scan_deadline) if scan_deadline else None
    completed_scans = scans.filter(effective_status="complete")
    failed_scans = scans.filter(effective_status="failed")
    scan_history = scans.exclude(effective_status__in=ACTIVE_RUNS)
    page = history_page(
        scan_history,
        ProcessingPage.SCANS,
        completed=completed_scans,
        failed=Q(effective_status="failed"),
    )
    return WorkSection(
        active_by_status(scans, "effective_status"),
        scan_counts,
        scan_counts["failed"],
        {
            "completed_scans": completed_scans[:COMPLETED_PREVIEW_LIMIT],
            "failed_scans": failed_scans[:NEEDS_ATTENTION_LIMIT],
            "scan_history": page,
        },
    ), refresh_ms
