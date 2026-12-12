"""Counts and bounded previews shared by processing workloads."""

from dataclasses import dataclass

from django.db.models import Count, QuerySet, Window

from core.models import AnalysisRun

ACTIVE_RUNS = ("queued", "running")
PROCESSED_RUNS = (
    AnalysisRun.Status.COMPLETE,
    AnalysisRun.Status.PARTIAL,
    AnalysisRun.Status.EMPTY,
    AnalysisRun.Status.INSUFFICIENT,
    AnalysisRun.Status.UNSUPPORTED,
)
NEEDS_ATTENTION_LIMIT = 3
COMPLETED_PREVIEW_LIMIT = 3


@dataclass(frozen=True)
class WorkSection:
    """Supply active rows and totals to the overview alongside template data."""

    active: QuerySet
    counts: dict
    failures: list
    context: dict


def status_counts(work, field="status"):
    return dict(work.values_list(field).annotate(count=Count("*")).order_by())


def failure_preview(queryset):
    """Count only the actionable attempts represented in this section."""
    return list(
        queryset.annotate(current_count=Window(Count("*")))[: NEEDS_ATTENTION_LIMIT + 1]
    )
