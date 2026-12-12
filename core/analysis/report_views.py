"""Read current case reports and their filtered measurements."""

from contextlib import nullcontext
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.views.decorators.http import require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.forms import report_form
from core.analysis.presentation import (
    measurement_formatter,
    prioritize_measurements,
)
from core.analysis.reports import REPORT_NAMES, report
from core.evidence.citation_navigation import citation_link
from core.evidence_chat.search_budget import timed_query
from core.usage_budget import reserve
from geo.analysis import presentation as geo_presentation
from geo.map_navigation import map_query
from phone.analysis import presentation as phone_presentation


@transaction.atomic
def _reserve_report(actor_id, case_id):
    for dimension, subject, limit in (
        ("installation", "all", 24),
        ("account", actor_id, 6),
        ("case", case_id, 12),
    ):
        if not reserve(
            f"vehicle-report-{dimension}",
            subject,
            limit=limit,
            window=timedelta(minutes=1),
        ):
            raise AnalysisError("report_request_limit")


@product_login_required
@require_safe
def current_report(request, case_id, name):
    case = get_case(request.user, case_id)
    if name == "vehicle-trips":
        return redirect(
            reverse("geo:case_map", args=(case.pk,), query=map_query(request.GET))
        )
    if name not in REPORT_NAMES:
        raise Http404("Report not found.")
    vehicle_report = name in {"vehicle-coverage", "vehicle-speed"}
    if vehicle_report and request.method == "HEAD":
        return HttpResponse()
    form = report_form(request.GET, case=case, report_name=name)
    filters_applied = any(
        request.GET.get(field)
        for field in (
            "start",
            "end",
            "vehicle_id",
            "participant_id",
            "other_participant_id",
            "duplicate_row",
        )
    )
    data = None
    limited = False
    if form.is_valid():
        values = form.cleaned_data
        try:
            if vehicle_report:
                _reserve_report(request.user.pk, case.pk)
            report_budget = (
                timed_query(error_code="report_budget_exhausted")
                if vehicle_report
                else nullcontext()
            )
            with report_budget:
                data = report(
                    case,
                    name,
                    page=request.GET.get("page", 1),
                    pair_page=request.GET.get("pair_page", 1),
                    duplicate_row=request.GET.get("duplicate_row") or None,
                    **{k: v or None for k, v in values.items()},
                )
        except ValidationError as error:
            form.add_error(None, error)
        except AnalysisError as error:
            if error.code not in {"report_budget_exhausted", "report_request_limit"}:
                raise
            limited = error.code == "report_request_limit"
            form.add_error(None, error_message(error.code))
    selected_names = []
    if data is not None:
        if form.is_bound:
            selected_names = [
                dict(form.fields[field].choices)[form.cleaned_data[field]]
                for field in ("vehicle_id", "participant_id", "other_participant_id")
                if form.cleaned_data.get(field)
            ]
        formatter = measurement_formatter(data, case=case, query=request.GET)
        data["measurements"] = formatter(data.get("metrics", {}))
        summary_fields = {
            "calls": (
                "Reported duration total (seconds, known only)",
                "Reported duration median (seconds, known only)",
                "Unknown duration",
                "Zero duration",
                "Duration distribution",
            ),
            "vehicle-coverage": (
                "Vehicles in selection",
                "Missing observation time in selection",
                "Intervals of at least 30 minutes",
                "Out-of-order CSV rows",
                "Negative receipt delays",
            ),
            "vehicle-speed": (
                "Known reported speeds",
                "Unknown reported speeds",
                "Zero reported speeds",
                "Reported speed median (km/h)",
                "Reported heading counts",
            ),
            "duplicates": ("Duplicate byte groups", "Occurrences in duplicate groups"),
        }
        prioritize_measurements(data, "Selected records", *summary_fields[name])
        for item in data["items"]:
            item["measurements"] = formatter(item.get("values", {}))
        if name == "calls":
            tables = phone_presentation.report_table(data)
        elif name in {"vehicle-coverage", "vehicle-speed"}:
            tables = geo_presentation.report_table(data, name)
        else:
            grouped = {}
            for item in data["items"]:
                grouped.setdefault(item["values"]["SHA-256"], []).append(item)
            tables = [
                {
                    "title": (
                        f"Group {items[0]['values']['Group']} · "
                        f"{items[0]['values']['Group occurrences']} identical files"
                    ),
                    "checksum": checksum,
                    "items": items,
                }
                for checksum, items in grouped.items()
            ]
    else:
        tables = []
    for table in tables:
        for item in table["items"]:
            item["anchor"] = f"report-record-{slugify(item['url'])}"
            origin = f"{request.get_full_path()}#{item['anchor']}"
            for source in (item, *item.get("related", ())):
                source["url"] = citation_link(
                    source["url"], origin, case.pk, "Back to report"
                )
    response = render(
        request,
        "core/analysis/report.html",
        case_context(case, request.user)
        | {
            "nav_section": "analysis",
            "form": form,
            "data": data,
            "name": name,
            "tables": tables,
            "filters_applied": filters_applied,
            "selected_names": selected_names,
            "duplicate_row": request.GET.get("duplicate_row", ""),
        },
        status=429 if limited else 200,
    )
    if limited:
        response["Retry-After"] = "60"
    return response
