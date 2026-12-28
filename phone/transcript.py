"""Calendar placement for the reader, independent of recorded event clocks."""

from django.db.models import Case, F, FilteredRelation, Q, When
from django.db.models.functions import Coalesce, TruncDate

from core.evidence.source_clocks import (
    message_event_clock,
    message_source_calendar_day,
)

TRANSCRIPT_ORDER = (
    "transcript_day",
    "transcript_at",
    "transcript_import",
    "transcript_position",
    "pk",
)


def transcript_messages(timeline, case):
    """Order by day, with date-only rows after that day's timed rows."""
    return (
        timeline.alias(
            screenshot=FilteredRelation(
                "screenshot_context", condition=Q(screenshot_context__case=case)
            ),
        )
        .annotate(
            estimated_at=F("screenshot__estimated_at"),
            estimated_date=F("screenshot__estimated_date"),
            transcript_at=Coalesce(message_event_clock(case), "estimated_at"),
            # Reviewed source order breaks ties for estimates within one import.
            transcript_import=Case(
                When(occurred_at__isnull=True, then=F("screenshot__import_id")),
            ),
            transcript_position=Case(
                When(occurred_at__isnull=True, then=F("screenshot__position")),
            ),
        )
        .alias(
            transcript_date=Coalesce(
                "estimated_date", message_source_calendar_day(case)
            )
        )
        .annotate(
            transcript_day=Coalesce("transcript_date", TruncDate("transcript_at")),
        )
        .order_by(*(F(field).asc(nulls_last=True) for field in TRANSCRIPT_ORDER))
    )


def transcript_days(timeline):
    return list(
        timeline.filter(transcript_day__isnull=False)
        .values_list("transcript_day", flat=True)
        .order_by("transcript_day")
        .distinct()
    )


def preceding_transcript_messages(timeline, row_id):
    """Rank the canonical display row, including null-last dates and times."""
    anchor = timeline.order_by().filter(pk=row_id).values(*TRANSCRIPT_ORDER).first()
    if anchor is None:
        return timeline.none()
    earlier = same = Q()
    for field in TRANSCRIPT_ORDER:
        value = anchor[field]
        before = (
            Q(**{f"{field}__isnull": False})
            if value is None
            else Q(**{f"{field}__lt": value})
        )
        earlier |= same & before
        same &= Q(**{field: value})
    return timeline.filter(earlier)
