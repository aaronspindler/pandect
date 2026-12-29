"""Choose exact members, review a comparison, and step back to each original."""

import json
from datetime import timedelta
from zoneinfo import ZoneInfo

from django import forms
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.http import require_http_methods, require_safe

from cases.permissions import case_context, get_case, get_case_for_verified_user
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.evidence import time_sources
from core.evidence.citation_navigation import citation_link
from core.evidence.date_review import ZONES
from core.evidence.queries import local_day_intervals
from core.evidence.source_clocks import attach_clock_details
from core.evidence.time_comparison import MAX_ROWS, digest, readings
from core.models import TimeComparison
from core.parsers import PREVIEW_BUSY_MESSAGE
from geo.trip_citations import MAX_OBSERVATIONS


class SelectionForm(forms.Form):
    rows = forms.MultipleChoiceField(
        label="Statement lines to review",
        widget=forms.CheckboxSelectMultiple,
        help_text=f"Choose up to {MAX_ROWS} lines. Separate replacements and refunds.",
    )
    zone = forms.ChoiceField(
        label="Display timezone", choices=[(z, z.replace("_", " ")) for z in ZONES]
    )
    minutes = forms.IntegerField(
        label="Comparison window in minutes",
        min_value=0,
        max_value=1440,
        initial=10,
        help_text="A pair on the boundary counts. Use zero for equal readings.",
    )

    def clean_rows(self):
        keys = self.cleaned_data["rows"]
        if len(keys) > MAX_ROWS or len(set(keys)) != len(keys):
            raise forms.ValidationError(f"Choose up to {MAX_ROWS} distinct lines.")
        return [key for key, _ in self.fields["rows"].choices if key in keys]


class DayFilter(forms.Form):
    day = forms.DateField(
        label="Show one day",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )


def _render(request, case, template, context, status=200):
    case = get_case_for_verified_user(
        request.user.pk,
        case.pk,
        edit=request.resolver_match.url_name == "compare_times",
    )
    return render(
        request,
        "core/evidence/" + template + ".html",
        {**case_context(case, request.user), "nav_section": "chronology", **context},
        status=status,
    )


def _history(case):
    return TimeComparison.objects.filter(case=case).select_related(
        "reviewed_by__historical_attribution"
    )


@product_login_required
@require_safe
def time_comparisons(request, case_id):
    case = get_case(request.user, case_id)
    page = Paginator(_history(case), 20).get_page(request.GET.get("page"))
    return _render(request, case, "time_comparisons", {"page": page})


def _choose(request, case, form, call):
    zone = form.cleaned_data["zone"]
    date = DayFilter(request.GET)
    context = {
        "form": date,
        "filters": [
            (k, v)
            for k in ("rows", "zone", "minutes", "call")
            for v in request.GET.getlist(k)
        ],
        "display_timezone": zone,
        "call": call,
        "limit": MAX_OBSERVATIONS,
    }
    if date.is_valid():
        intervals = None
        if day := date.cleaned_data["day"]:
            try:
                intervals = local_day_intervals(day, ZoneInfo(zone))
            except OverflowError:
                date.add_error("day", "Choose a date within this timezone’s range.")
        if not date.errors:
            choices = time_sources.member_choices if call else time_sources.call_choices
            context["page"] = Paginator(choices(case, intervals), 25).get_page(
                request.GET.get("page")
            )
    return _render(request, case, "time_choices", context, 400 if date.errors else 200)


@transaction.atomic
def _save(request, comparison, sources, rows):
    case = get_case(request.user, comparison.case_id, edit=True, lock=True)
    time_sources.recheck_selection(
        case, comparison.result, sources, rows, comparison.call, comparison.member
    )
    saved = (
        _history(case)
        .filter(reviewed_by=request.user, fingerprint=comparison.fingerprint)
        .first()
    )
    # Verification can change while this request waits for the case lock.
    get_case_for_verified_user(request.user.pk, case.pk, edit=True)
    if saved is None:
        comparison.save()
        saved = comparison
    return redirect("core:evidence:time_comparison", case.pk, saved.pk)


def _busy(request, case):
    return _render(
        request, case, "time_comparison", {"busy": PREVIEW_BUSY_MESSAGE}, 503
    )


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
def compare_times(request, case_id, result_id):
    case = get_case(request.user, case_id, edit=True)
    try:
        result, rows, sources, call, member = time_sources.checked_sources(
            case,
            request.user.pk,
            result_id,
            request.GET.get("call"),
            request.GET.get("member"),
        )
    except AnalysisError:
        return _busy(request, case)
    form = SelectionForm(
        request.GET if "minutes" in request.GET or "zone" in request.GET else None,
        initial={
            "zone": timezone.get_current_timezone_name(),
            "rows": request.GET.getlist("rows"),
        },
    )
    form.fields["rows"].choices = [
        (
            key,
            f"{sources[row['document_id']].title} · "
            f"Page {row['page']}, line {row['line']} · "
            f"{row['kind']} · {row['reference'] or 'Unknown reference'} · "
            f"{row['party'] or 'Unknown party'} · "
            f"Posted {row['posted'] or 'date unknown'}"
            + (f" · Authorized {row['authorized']}" if row["authorized"] else ""),
        )
        for key, row in rows.items()
    ]
    if not form.is_valid() or request.GET.get("change"):
        if request.method == "POST":
            raise Http404
        return _render(
            request,
            case,
            "time_selection",
            {"form": form, "result": result, "has_rows": bool(rows)},
            400 if form.errors else 200,
        )
    options = form.cleaned_data
    if not member:
        if request.method == "POST":
            raise Http404
        return _choose(request, case, form, call)
    comparison = TimeComparison(
        case=case,
        reviewed_by=request.user,
        member=member,
        result=result,
        rows=options["rows"],
        timezone=options["zone"],
        window_minutes=options["minutes"],
    )
    if call.communication_kind == "phone-call":
        comparison.phone_call = call
    else:
        comparison.facetime = call
    try:
        data = readings(comparison, verified_rows=rows)
    except ValidationError:
        raise Http404("Comparison unavailable.") from None
    comparison.fingerprint = digest(data)
    revision = salted_hmac(
        "compare-times",
        f"{request.user.pk}:{comparison.fingerprint}",
        algorithm="sha256",
    ).hexdigest()
    conflict = False
    if request.method == "POST":
        if constant_time_compare(revision, request.POST.get("revision", "")):
            return _save(request, comparison, sources, rows)
        conflict = True
    return _review(
        request, comparison, data, sources, revision=revision, conflict=conflict
    )


@product_login_required
@require_safe
def time_comparison(request, case_id, comparison_id):
    case = get_case(request.user, case_id)
    saved = get_object_or_404(_history(case), pk=comparison_id)
    saved.case = case
    try:
        key = (
            f"phone-call:{saved.phone_call_id}"
            if saved.phone_call_id
            else f"facetime:{saved.facetime_id}"
        )
        saved.result, rows, sources, call, saved.member = time_sources.checked_sources(
            case, request.user.pk, saved.result_id, key, str(saved.member_id)
        )
        if saved.phone_call_id:
            saved.phone_call = call
        else:
            saved.facetime = call
        data = saved.checked_readings(verified_rows=rows)
    except AnalysisError:
        return _busy(request, case)
    except Http404, ValidationError:
        if "download" in request.GET:
            raise Http404("Comparison unavailable.") from None
        return _render(
            request, case, "time_comparison", {"comparison": saved, "unavailable": True}
        )
    return _review(request, saved, data, sources)


def _duration(seconds):
    if seconds % 60 == 0:
        minutes = int(seconds // 60)
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    return str(timedelta(seconds=seconds))


def _review(request, comparison, data, sources, *, revision="", conflict=False):
    case = comparison.case
    call, member = comparison.call, comparison.member
    observation = member.input.observation
    timed = [
        {
            "id": call.pk,
            "kind": call.communication_kind,
            "title": call.title,
            "event_at": call.occurred_at,
            "event_label": "Occurred",
        },
        {
            "id": observation.pk,
            "kind": "vehicle-location",
            "title": observation.title,
            "event_at": observation.observed_at,
            "event_label": "Observed",
        },
    ]
    attach_clock_details(case, timed)
    coverage = {"trip_sampling_gap_seconds": member.trip.largest_gap_seconds}
    if call.import_row_id:
        omitted = call.import_row.batch.rows.exclude(disposition="published").count()
        coverage["unpublished_call_rows"] = omitted
        timed[0]["clock_fields"].append(("Source precision", "Second"))
    if observation.import_batch_id:
        coverage["invalid_vehicle_rows"] = observation.import_batch.invalid_count
    for row in timed:
        row["url"] = reverse(
            "core:evidence:detail", args=(case.pk, row["kind"], row["id"])
        )
        row["step_label"] = row["title"]
    if not revision and request.GET.get("download") == "1":
        return _download(request, comparison, data, coverage, timed)
    timed.sort(key=lambda row: row["event_at"])
    dated = []
    for row in data["rows"]:
        address = f"{comparison.result_id}.{row['index']}.{row['line_object']}"
        dated.append(
            {
                "entry": row,
                "step_label": f"{row['kind']} · Page {row['page']}, line {row['line']}",
                "title": sources[row["document_id"]].title,
                "url": reverse(
                    "core:evidence:detail",
                    args=(case.pk, "document", row["document_id"]),
                    query={"document_page": row["page"], "statement_cell": address},
                    fragment="document-preview",
                ),
            }
        )
    lanes = timed + dated
    try:
        step = int(request.GET.get("step", "1"))
    except ValueError:
        raise Http404 from None
    if not 1 <= step <= len(lanes):
        raise Http404
    for number, row in enumerate(lanes, 1):
        query = request.GET.copy() if revision else QueryDict(mutable=True)
        query["step"] = number
        origin = f"{request.path}?{query.urlencode()}#comparison-source-{number}"
        row["number"] = number
        row["url"] = citation_link(
            row["url"], origin, case.pk, "Back to time comparison"
        )
        if row.get("export_url"):
            row["export_url"] = citation_link(
                row["export_url"], origin, case.pk, "Back to time comparison"
            )
    return _render(
        request,
        case,
        "time_comparison",
        {
            "comparison": comparison,
            "revision": revision,
            "conflict": conflict,
            "display_timezone": comparison.timezone,
            "timed": timed,
            "dated": dated,
            "current": lanes[step - 1],
            "step": step,
            "total": len(lanes),
            "elapsed": _duration(data["elapsed_seconds"]),
            "tie": not data["elapsed_seconds"],
            "within": data["within_window"],
            "gap": _duration(member.trip.largest_gap_seconds),
            "coverage": coverage,
        },
        409 if conflict else 200,
    )


def _download(request, comparison, data, coverage, timed):
    content = json.dumps(
        {
            "comparison_id": str(comparison.pk),
            "reviewed_by": comparison.reviewed_by.history_display_name(comparison.case),
            "reviewed_at": comparison.created_at.isoformat(),
            "comparison": data,
            "clock_details": {
                row["kind"]: {
                    "fields": row["clock_fields"],
                    "warning": row.get("clock_note", ""),
                    "source_row": row.get("source_row"),
                }
                for row in timed
            },
            "coverage": coverage,
            "scope": (
                "Selected call start and trip observation only. "
                "Statement lines are unsequenced within their dates."
            ),
        },
        ensure_ascii=False,
        indent=2,
    )
    get_case_for_verified_user(request.user.pk, comparison.case_id)
    response = HttpResponse(content, content_type="application/octet-stream")
    response["Content-Disposition"] = (
        f'attachment; filename="time-comparison-{comparison.pk}.json"'
    )
    return response
