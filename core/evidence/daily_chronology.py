"""Read one local day of retained sources and validated groupings."""

from datetime import UTC, date, datetime, time, timedelta
from heapq import merge
from itertools import islice, pairwise
from operator import itemgetter
from sys import maxsize

from django import forms
from django.db.models import F, Value
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from cases.permissions import case_context
from core.evidence.citation_navigation import citation_link
from core.evidence.queries import (
    in_intervals,
    local_date_range,
    local_day_intervals,
    scoped_evidence,
)
from core.evidence.source_clocks import (
    attach_daily_message_clocks,
    set_call_interval,
    timestamp_fields,
    timestamp_records,
)
from core.evidence.types import (
    CALL_KINDS,
    KIND_LABELS,
    KINDS,
    LOCATION_KINDS,
)
from geo.daily_chronology import (
    attach_daily_location_details,
    daily_location_rows,
    daily_trip_covers,
)
from phone.daily_chronology import attach_daily_message_previews, daily_message_rows
from phone.presentation import call_party_labels

PAGE_SIZE = 25
DAY = timedelta(days=1)
ROW_LABELS = KIND_LABELS | {
    "conversation": "Conversation",
    "message": "Reported text message",
    "phone-call": "Reported phone call",
    "facetime": "Reported FaceTime call",
    **{
        kind: f"Reported {KIND_LABELS[kind].lower()} observation"
        for kind in LOCATION_KINDS
    },
    "trip": "Possible trip",
    "collected": "Collected",
}


class DayForm(forms.Form):
    day = forms.DateField(label="Date", widget=forms.DateInput(attrs={"type": "date"}))

    def clean_day(self):
        day = self.cleaned_data["day"]
        try:
            self.intervals = local_day_intervals(day, timezone.get_current_timezone())
        except OverflowError as error:
            raise forms.ValidationError(
                "Choose a date with a valid start and end in this timezone."
            ) from error
        return day


def _nearest_stamp(case, *, start=None, end=None, forward=False):
    # Each source contributes at most one timestamp, including on large imports.
    order = "stamp" if forward else "-stamp"
    branches = []
    for kind in KINDS:
        for field, _ in timestamp_fields(kind, "all"):
            records = scoped_evidence(case, kind).filter(is_archived=False)
            query = timestamp_records(records, case, kind, field)
            query = query.filter(local_date_range(field, start=start, end=end))
            branches.append(
                query.annotate(stamp=F(field))
                .values_list("stamp", flat=True)
                .order_by(order)[:1]
            )
    return branches[0].union(*branches[1:], all=True).order_by(order).first()


def _nearest_recorded_day(case, *, day=None, forward=False):
    if day == (date.max if forward else date.min):
        return None
    start = day + DAY if day and forward else None
    end = day - DAY if day and not forward else None
    stamp = _nearest_stamp(case, start=start, end=end, forward=forward)
    if stamp is None:
        return None
    candidate = timezone.localdate(stamp)
    # A later instant can belong to an earlier date in a rollback across
    # midnight. Check the intervening date only for split days, keeping the
    # normal seek ordered on indexed timestamps.
    if date.min < candidate < date.max:
        intervals = local_day_intervals(candidate, timezone.get_current_timezone())
        for (_, before), (after, _) in pairwise(intervals):
            if before == after:
                continue
            other = timezone.localdate(before)
            if (start and other < start) or (end and other > end):
                continue
            if (other < candidate) == forward and (
                _nearest_stamp(case, start=other, end=other)
                or daily_trip_covers(case, before)
            ):
                return other
    return candidate


def _adjacent_populated_day(case, day, intervals, *, forward=False):
    recorded = _nearest_recorded_day(case, day=day, forward=forward)
    if recorded is None and len(intervals) < 2:
        return None
    # A trip can continue into a date with no originals. A split day has
    # multiple boundaries, even when both trip endpoints fall on this day.
    if not intervals:
        # A skipped date has no duration. Seek either side of the jump.
        jump = timezone.make_aware(datetime.combine(day + DAY, time.min)).astimezone(
            UTC
        )
        intervals = [(jump, jump)]
    for start, end in intervals:
        instant = end if forward else start - timedelta.resolution
        adjacent = timezone.localdate(instant)
        if adjacent == day or (adjacent > day) != forward:
            continue
        if recorded is not None and (
            adjacent >= recorded if forward else adjacent <= recorded
        ):
            continue
        if daily_trip_covers(case, instant):
            return adjacent
    return recorded


def _collected(case, intervals):
    queries = [
        scoped_evidence(case, kind)
        .filter(in_intervals("collected_at", intervals), is_archived=False)
        .annotate(source_kind=Value(kind))
        .order_by()
        .values("id", "collected_at", "source_kind", "title")
        for kind in KINDS
    ]
    for row in (
        queries[0]
        .union(*queries[1:], all=True)
        .order_by("collected_at", "source_kind", "id")
        .iterator(chunk_size=PAGE_SIZE)
    ):
        source_kind = row["source_kind"]
        yield {
            "at": row["collected_at"],
            "kind": "collected",
            "id": row["id"],
            "source_kind": source_kind,
            "title": row["title"],
            "detail": KIND_LABELS[source_kind],
        }


def _calls(case, kind, intervals):
    calls = (
        scoped_evidence(case, kind)
        .filter(in_intervals("occurred_at", intervals), is_archived=False)
        .select_related("sender", "recipient", "import_row__batch")
        .defer("import_row__batch__selection", "import_row__overlap_candidates")
        .order_by("occurred_at", "pk")
    )
    for call in calls.iterator(chunk_size=PAGE_SIZE):
        yield {
            "at": call.occurred_at,
            "kind": kind,
            "id": call.pk,
            "call": call,
        }


def _day_page(case, intervals, number):
    entries = merge(
        daily_message_rows(case, intervals),
        daily_location_rows(case, intervals),
        *(_calls(case, kind, intervals) for kind in CALL_KINDS),
        _collected(case, intervals),
        key=itemgetter("at"),
    )
    offset = (number - 1) * PAGE_SIZE
    rows = list(islice(entries, offset, offset + PAGE_SIZE + 1))
    if not rows and number > 1:
        raise Http404("Timeline page unavailable.")
    more = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]
    attach_daily_location_details(case, rows)
    attach_daily_message_previews(case, rows)
    attach_daily_message_clocks(case, rows)
    for row in rows:
        if call := row.pop("call", None):
            set_call_interval(row, call.occurred_at, call.duration)
            sender, recipient = call_party_labels(call)
            row["title"] = f"{sender} to {recipient}"
            row["detail"] = (
                f"Duration {call.duration}" if call.duration is not None else ""
            )
        if "url" not in row:
            row["url"] = reverse(
                "core:evidence:detail",
                args=(case.pk, row.get("source_kind", row["kind"]), row["id"]),
            )
    return rows, more


def daily_chronology(request, case):
    account_timezone = timezone.get_current_timezone_name()
    show_utc = request.GET.get("clock") == "utc"
    if "day" not in request.GET:
        day = _nearest_recorded_day(case) or timezone.localdate()
        query = {"view": "day", "day": day.isoformat()}
        if show_utc:
            query["clock"] = "utc"
        return redirect(
            reverse("core:evidence:chronology", args=(case.pk,), query=query)
        )

    form = DayForm(request.GET)
    context = {
        **case_context(case, request.user),
        "nav_section": "chronology",
        "form": form,
        "account_timezone": account_timezone,
        "display_timezone": "UTC" if show_utc else account_timezone,
        "show_utc": show_utc,
        "rows": [],
    }
    if not form.is_valid():
        return render(
            request, "core/evidence/daily_chronology.html", context, status=400
        )

    day = form.cleaned_data["day"]
    try:
        page = int(request.GET.get("page", 1))
    except ValueError:
        raise Http404("Timeline page unavailable.") from None
    if not 1 <= page < maxsize // PAGE_SIZE:
        raise Http404("Timeline page unavailable.")
    rows, more = _day_page(case, form.intervals, page)
    origin = request.get_full_path()
    for row in rows:
        row["label"] = ROW_LABELS[row["kind"]]
        row.setdefault("start_at", row["at"])
        kind = row["kind"]
        if kind == "collected":
            kind += f"-{row['source_kind']}"
        row["anchor"] = f"timeline-{day.isoformat()}-{kind}-{row['id']}"
        row["url"] = citation_link(
            row["url"], f"{origin}#{row['anchor']}", case.pk, "Back to daily timeline"
        )
    recorded = {"start": day.isoformat(), "end": day.isoformat()}
    if show_utc:
        recorded["clock"] = "utc"
    context.update(
        day=day,
        recorded_url=reverse(
            "core:evidence:chronology", args=(case.pk,), query=recorded
        ),
        rows=rows,
        previous_day=_adjacent_populated_day(case, day, form.intervals),
        next_day=_adjacent_populated_day(case, day, form.intervals, forward=True),
        page_number=page,
        previous_page=page - 1 if page > 1 else None,
        next_page=page + 1 if more else None,
    )
    return render(request, "core/evidence/daily_chronology.html", context)
