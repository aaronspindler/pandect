"""A read-only week of conversation messages and vehicle observations."""

from contextlib import closing
from datetime import date, timedelta

from django import forms
from django.db.models import Case, F, When
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from cases.permissions import case_context
from core.analysis.errors import AnalysisError
from core.analysis.graph import case_citations
from core.analysis.graph_groups import (
    MESSAGE,
    VEHICLE,
    activity_groups,
    activity_timeline,
    activity_window,
)
from core.evidence.activity_hours import collection_statement, day_hours
from core.evidence.citation_navigation import citation_link
from core.evidence.queries import active_at_cutoff, scoped_evidence

WEEK = timedelta(days=7)
MAX_WEEK_ORIGINALS = 50_000
SOURCES = (
    ("conversation", "conversations", "messages", "Messages"),
    ("vehicle", "vehicles", "observations", "Vehicle observations"),
)


class CalendarForm(forms.Form):
    conversation = forms.ChoiceField(
        required=False,
        error_messages={
            "invalid_choice": "Choose an available conversation in this case."
        },
    )
    vehicle = forms.ChoiceField(
        required=False,
        error_messages={"invalid_choice": "Choose an available vehicle in this case."},
    )
    day = forms.DateField(label="Date", widget=forms.DateInput(attrs={"type": "date"}))

    def clean_day(self):
        day = self.cleaned_data["day"]
        self.monday = day - timedelta(days=day.weekday())
        if not date.min + WEEK <= self.monday <= date.max - WEEK:
            raise forms.ValidationError("Choose a date with a complete local week.")
        return day


def _count_week(rows, kind, targets, cited, week, zone):
    """Count distinct originals, then place each grouped message once per day."""
    fields = (
        ("transcript_at", "estimated_at", "estimated_date")
        if kind == MESSAGE
        else ("observed_at",)
    )
    records = (
        activity_window(rows, kind, min(week), max(week))
        .order_by()
        .values_list("pk", "transcript_day", *fields)
    )
    # A recorded time takes precedence over a date alone within a copy group.
    # Never turn an investigator's estimate into an hour of recorded activity.
    placed = {}
    estimated = set()
    with closing(records[: MAX_WEEK_ORIGINALS + 1].iterator()) as stream:
        for index, (pk, day, stamp, *estimates) in enumerate(stream):
            if index == MAX_WEEK_ORIGINALS:
                raise AnalysisError("graph_budget_exhausted")
            day = day or timezone.localdate(stamp, zone)
            entry = week[day]
            entry["originals"] += 1
            entry["cited"] += pk in cited
            key = (day, targets.get(pk, pk))
            if any(estimates):
                estimated.add(key)
                continue
            previous = placed.get(key)
            if previous is None or (stamp is not None and stamp < previous):
                placed[key] = stamp
    for day, _ in estimated:
        week[day]["estimates"] += 1
    for (day, _), stamp in placed.items():
        entry = week[day]
        entry["count"] += 1
        if stamp is None:
            entry["date_only"] += 1
            continue
        for slot in entry["hours"][stamp.astimezone(zone).hour]:
            if slot["start"] <= stamp < slot["end"]:
                slot["count"] += 1
                break
        else:
            # A timezone data mismatch must never silently drop a timed record.
            raise AnalysisError("graph_budget_exhausted")


def _lane(case, group, section, active, cited, days, zone, origin):
    kind, rows, targets = activity_timeline(case, group, active)
    # Include secondary acquisitions. The first export alone cannot establish
    # coverage for a conversation that also contains other sources.
    document = (
        Case(
            When(
                source_contexts__case=case,
                source_contexts__source_document__case=case,
                source_contexts__source_sha256=F(
                    "source_contexts__source_document__sha256"
                ),
                then="source_contexts__source_document_id",
            )
        )
        if kind == MESSAGE
        else "import_batch__document_id"
    )
    statement = collection_statement(case, rows, document)

    def originals(day):
        url = reverse(
            "core:analysis:graph",
            args=[case.pk],
            query={
                "view": "list",
                "section": section,
                "group": group.key,
                "day": day,
                "zone": str(zone),
            },
            fragment="day-heading",
        )
        return citation_link(url, origin, case.pk, "Back to activity calendar")

    week = {
        day: {
            **day_hours(day, zone, statement),
            "count": 0,
            "originals": 0,
            "cited": 0,
            "estimates": 0,
            "date_only": 0,
        }
        for day in days
    }
    _count_week(rows, kind, targets, cited[kind], week, zone)
    for day, entry in week.items():
        if entry["originals"]:
            entry["url"] = originals(day.isoformat())
    return {
        "group": group,
        "statement": statement,
        "unplaced": originals("unknown")
        if activity_window(rows, kind, None, None).exists()
        else "",
        "week": week,
    }


def activity_calendar(request, case):
    zone = timezone.get_current_timezone()
    show_utc = request.GET.get("clock") == "utc"
    data = request.GET.copy()
    data.setdefault("day", timezone.localdate().isoformat())
    form = CalendarForm(data)
    active = {
        kind: active_at_cutoff(scoped_evidence(case, kind), kind, None)
        for kind in (MESSAGE, VEHICLE)
    }
    choices = {}
    for field, section, _, _ in SOURCES:
        groups = activity_groups(
            case, section, active, {MESSAGE: (), VEHICLE: ()}, data.get(field)
        )
        groups.sort(key=lambda group: (group.title.casefold(), group.key))
        choices[field] = {group.key: group for group in groups}
        form.fields[field].choices = [
            ("", f"Choose a {field}" if groups else f"No {section} available"),
            *((group.key, f"{group.title} · {group.label}") for group in groups),
        ]

    context = case_context(case, request.user) | {
        "nav_section": "chronology",
        "form": form,
        "account_timezone": str(zone),
        "show_utc": show_utc,
        "hours": range(24),
        "recorded_url": reverse("core:evidence:chronology", args=[case.pk]),
    }
    template = "core/evidence/activity_calendar.html"
    if not form.is_valid():
        return render(request, template, context, status=400)
    selection = form.cleaned_data
    selected = selection["day"]
    monday = form.monday

    def url(day):
        return reverse(
            "core:evidence:chronology",
            args=[case.pk],
            query={
                "view": "calendar",
                "zone": str(zone),
                "day": day.isoformat(),
                **{field: selection[field] for field in choices if selection[field]},
                **({"clock": "utc"} if show_utc else {}),
            },
            fragment="activity-week",
        )

    days = {}
    for i in range(7):
        day = monday + timedelta(days=i)
        days[day] = {"day": day, "url": url(day)}
    lanes = []
    cited = case_citations(case) if any(selection[k] for k in choices) else {}
    for field, section, key, label in SOURCES:
        if selection[field]:
            group = choices[field][selection[field]]
            lane = _lane(case, group, section, active, cited, days, zone, url(selected))
            lane["label"] = label
            lanes.append(lane)
            for day, entry in lane["week"].items():
                days[day][key] = entry
    context.update(
        recorded_url=reverse(
            "core:evidence:chronology",
            args=[case.pk],
            query={"start": selected.isoformat(), "end": selected.isoformat()}
            | ({"clock": "utc"} if show_utc else {}),
        ),
        lanes=lanes,
        days=list(days.values()),
        selected=days[selected],
        single_day=selected,
        previous_week=url(selected - WEEK) if monday >= date.min + 2 * WEEK else "",
        next_week=url(selected + WEEK) if monday <= date.max - 2 * WEEK else "",
    )
    return render(request, template, context)
