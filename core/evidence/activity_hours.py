"""Reported collection and actual local hours for the activity calendar."""

import re
from datetime import date, datetime, timedelta
from hashlib import sha256

from django.db.models.functions import Left
from django.urls import reverse

from core.evidence.queries import local_day_intervals, offset_change, scoped_evidence

STAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
INTERVAL = re.compile(rf"\r?\nFrom ({STAMP}) until ({STAMP})")


def collection_statement(case, rows, document_field):
    """Support a single explicit, retained statement about one exact export."""
    documents = list(
        rows.order_by().values_list(document_field, flat=True).distinct()[:2]
    )
    if len(documents) != 1 or not documents[0]:
        return None
    active = scoped_evidence(case, "document").filter(is_archived=False)
    document = active.filter(pk=documents[0]).only("sha256").first()
    if (
        not document
        or active.filter(sha256=document.sha256).exclude(pk=document.pk).exists()
    ):
        return None
    prefix = f"Continuous collection for export SHA-256 {document.sha256}"
    statements = list(
        scoped_evidence(case, "text")
        .filter(is_archived=False, body__startswith=prefix)
        .annotate(statement=Left("body", 180))
        .only("title", "sha256")
        .order_by()[:2]
    )
    if len(statements) != 1:
        return None
    source = statements[0]
    match = INTERVAL.fullmatch(source.statement.removeprefix(prefix))
    if not match or sha256(source.statement.encode()).hexdigest() != source.sha256:
        return None
    try:
        start, end = map(datetime.fromisoformat, match.groups())
    except ValueError:
        return None
    if start >= end or start.date() == date.min or end.date() == date.max:
        return None
    return {
        "title": source.title,
        "url": reverse("core:evidence:detail", args=[case.pk, "text", source.pk]),
        "export": reverse(
            "core:evidence:detail", args=[case.pk, "document", document.pk]
        ),
        "start": start,
        "end": end,
    }


def _coverage(intervals, statement):
    if statement and intervals:
        start, end = statement["start"], statement["end"]
        if all(start <= left and right <= end for left, right in intervals):
            return "Reported"
        if any(start < right and end > left for left, right in intervals):
            return "Partial"
    return "Unknown"


def day_hours(day, zone, statement):
    """Split the UTC timeline at local hours and any intervening offset change."""
    intervals = local_day_intervals(day, zone)
    hours = [[] for _ in range(24)]
    for start, end in intervals:
        while start < end:
            local = start.astimezone(zone)
            boundary = start + timedelta(
                hours=1, minutes=-local.minute, seconds=-local.second
            )
            stop = min(end, boundary)
            if stop.astimezone(zone).utcoffset() != local.utcoffset():
                stop = offset_change(start, stop, zone)
            seconds = (stop - start).seconds
            shortened = ""
            if seconds < 3600:
                clock = local.strftime("%H:%M:%S" if local.second else "%H:%M")
                duration = f"{seconds} s" if seconds % 60 else f"{seconds // 60} min"
                shortened = f"{clock} · {duration}"
            hours[local.hour].append(
                {
                    "start": start,
                    "end": stop,
                    "shortened": shortened,
                    "offset": local.isoformat(timespec="minutes")[16:].replace(
                        "-", "−"
                    ),
                    "coverage": _coverage([(start, stop)], statement),
                    "count": 0,
                }
            )
            start = stop
    return {"coverage": _coverage(intervals, statement), "hours": hours}
