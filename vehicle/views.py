import logging
from functools import partial
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q, Value
from django.db.models.deletion import RestrictedError
from django.db.models.functions import Concat
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe
from django.views.decorators.vary import vary_on_headers

from cases.deletion import CASCADE_CONFLICT, CaseDeletionBlocked, delete_case_record
from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.reports import report
from core.evidence.queries import same_case_evidence
from geo.map_navigation import (
    import_trips_return_query,
    prerequisite_return,
    trip_intake_params,
    vehicle_import_origin,
)
from geo.models import VehicleLocationImport
from ui.dialogs import form_saved, render_quick_form, render_record, wants_record
from ui.live import render_live
from ui.navigation import list_params, list_query
from vehicle.forms import VehicleDeleteForm, VehicleForm
from vehicle.models import Vehicle

logger = logging.getLogger("pandect.vehicles")


def _log_vehicle_change(event, case_id, vehicle_id):
    transaction.on_commit(
        partial(
            logger.info,
            "event=%s case_id=%s target=Vehicle/%s",
            event,
            case_id,
            vehicle_id,
        )
    )


@product_login_required
@require_safe
def vehicle_list(request, case_id):
    case = get_case(request.user, case_id)
    params = list_params(request)
    query = params.get("q", "")
    vehicles = Vehicle.objects.filter(case=case)
    from core.case_search.discovery import discover

    results = discover(case, request.user, query, kind="vehicle", records=True)
    if query:
        if results.notice:
            vehicles = vehicles.alias(name=Concat("make", Value(" "), "model")).filter(
                Q(name__icontains=query)
                | Q(license_plate__icontains=query)
                | Q(vin__icontains=query)
                | Q(color__icontains=query)
                | Q(year__icontains=query)
            )
        else:
            vehicles = vehicles.filter(pk__in=results.records["vehicle"])
    page = Paginator(vehicles, 25).get_page(request.GET.get("page"))
    return render_live(
        request,
        "vehicle/list.html",
        {
            **case_context(case, request.user),
            "page_obj": page,
            "query": query,
            "search_notice": results.notice,
            "list_params": params,
            "list_query": urlencode(params),
        },
        collection=True,
    )


@product_login_required
@require_safe
@vary_on_headers("X-Pandect-Form")
def vehicle_detail(request, case_id, vehicle_id):
    case = get_case(request.user, case_id)
    vehicle = get_object_or_404(Vehicle, case=case, pk=vehicle_id)
    context = case_context(case, request.user) | {"vehicle": vehicle}
    if wants_record(request):
        return render_record(request, "vehicle/detail.html", context)
    trip_report = report(
        case,
        "vehicle-trips",
        vehicle_id=vehicle.pk,
        page_size=5,
        gap_page=request.GET.get("gap_page", 1),
    )
    observations = same_case_evidence(
        vehicle.location_evidence.filter(case=case, is_archived=False)
    ).order_by(F("observed_at").desc(nulls_last=True), "-created_at", "pk")
    return render_live(
        request,
        "vehicle/detail.html",
        {
            **context,
            "trip_report": trip_report,
            "imports": Paginator(
                VehicleLocationImport.referencing_vehicle(vehicle)
                .filter(document__case=case)
                .select_related("document")
                .order_by("-created_at", "pk"),
                25,
            ).get_page(request.GET.get("imports_page")),
            "more_trips": trip_report["page_obj"].has_next(),
            "latest_observation": observations.filter(
                observed_at__isnull=False
            ).first(),
            "locations": Paginator(observations, 25).get_page(
                request.GET.get("locations_page")
            ),
            "list_query": list_query(request),
        },
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def vehicle_create(request, case_id, import_id=None):
    with transaction.atomic():
        case = get_case(request.user, case_id, edit=True, lock=request.method == "POST")
        review_url = ""
        if import_id is not None:
            batch = get_object_or_404(
                VehicleLocationImport.objects.select_related("document"),
                pk=import_id,
                case=case,
                document__case=case,
            )
            trips_params = trip_intake_params(case, request.GET, encoded=True)
            review_url = reverse(
                "geo:vehicle_import_review",
                args=(case.pk, batch.pk),
                query=import_trips_return_query(trips_params)
                or vehicle_import_origin(case, request.GET),
            )
            if (
                batch.document.is_archived
                or batch.status != "review"
                or batch.completed_at
                or batch.invalid_count
            ):
                return redirect(review_url)
            review_url += "#mapping-heading"
        vehicle = Vehicle(case=case)
        form = VehicleForm(
            request.POST if request.method == "POST" else None, instance=vehicle
        )
        if request.method == "POST" and form.is_valid():
            vehicle = form.save(commit=False)
            vehicle.case = case
            vehicle.save(force_insert=True)
            _log_vehicle_change("vehicle_created", case.pk, vehicle.pk)
            if review_url:
                messages.success(request, "Vehicle added.")
                return redirect(review_url)
            if target := prerequisite_return(request, case, vehicle):
                return form_saved(request, "Vehicle added.", target)
            url = reverse(
                "vehicle:detail", kwargs={"case_id": case.pk, "vehicle_id": vehicle.pk}
            )
            if query := list_query(request):
                url += f"?{query}"
            return form_saved(request, "Vehicle added.", url)
    return render_quick_form(
        request,
        "vehicle/form.html",
        {
            **case_context(case, request.user),
            "form": form,
            "creating": True,
            "resume_url": prerequisite_return(request, case, vehicle),
            "review_url": review_url,
            "list_query": list_query(request),
        },
        status=400 if request.method == "POST" else 200,
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def vehicle_edit(request, case_id, vehicle_id):
    latest_vehicle = None
    with transaction.atomic():
        case = get_case(request.user, case_id, edit=True, lock=request.method == "POST")
        vehicles = Vehicle.objects.filter(case=case)
        if request.method == "POST":
            vehicles = vehicles.select_for_update()
        vehicle = get_object_or_404(vehicles, pk=vehicle_id)
        form = VehicleForm(
            request.POST if request.method == "POST" else None, instance=vehicle
        )
        if request.method == "POST" and form.is_valid():
            if form.has_record_changes():
                form.save(commit=False).save(force_update=True)
                _log_vehicle_change("vehicle_updated", case.pk, vehicle.pk)
            url = reverse(
                "vehicle:detail", kwargs={"case_id": case.pk, "vehicle_id": vehicle.pk}
            )
            if query := list_query(request):
                url += f"?{query}"
            return form_saved(request, "Vehicle details saved.", url)
        if form.stale:
            latest_vehicle = Vehicle.objects.get(pk=vehicle.pk, case=case)
            form.refresh_revision()
    return render_quick_form(
        request,
        "vehicle/form.html",
        {
            **case_context(case, request.user),
            "form": form,
            "vehicle": vehicle,
            "latest_vehicle": latest_vehicle,
            "creating": False,
            "list_query": list_query(request),
        },
        status=form.response_status,
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def vehicle_delete(request, case_id, vehicle_id):
    with transaction.atomic():
        case = get_case(
            request.user, case_id, owner=True, lock=request.method == "POST"
        )
        vehicles = Vehicle.objects.filter(case=case)
        if request.method == "POST":
            vehicles = vehicles.select_for_update()
        vehicle = get_object_or_404(vehicles, pk=vehicle_id)
        locations = Paginator(
            same_case_evidence(vehicle.location_evidence.filter(case=case))
            .order_by("-observed_at", "pk")
            .values("pk", "title", "is_archived"),
            25,
        ).get_page(request.GET.get("locations_page"))
        imports = Paginator(
            VehicleLocationImport.referencing_vehicle(vehicle)
            .filter(document__case=case)
            .order_by("-created_at", "pk")
            .values("pk", "document__original_filename", "document__is_archived"),
            25,
        ).get_page(request.GET.get("imports_page"))
        form = VehicleDeleteForm(
            request.POST if request.method == "POST" else None, instance=vehicle
        )
        if request.method == "POST" and not (locations or imports) and form.is_valid():
            try:
                delete_case_record(vehicle, case.pk)
            except CaseDeletionBlocked:
                form.add_error(None, CASCADE_CONFLICT)
            except RestrictedError:
                form.add_error(
                    None,
                    "This vehicle is still linked to retained location evidence "
                    "or a retained location import.",
                )
            else:
                _log_vehicle_change("vehicle_deleted", case.pk, vehicle_id)
                messages.success(request, "Vehicle record deleted.")
                url = reverse("vehicle:list", kwargs={"case_id": case.pk})
                if query := list_query(request):
                    url += f"?{query}"
                return redirect(url)
        if form.stale:
            form.refresh_revision()
            form.data.pop("confirm", None)
    return render(
        request,
        "vehicle/delete.html",
        {
            **case_context(case, request.user),
            "vehicle": vehicle,
            "form": form,
            "locations": locations,
            "imports": imports,
            "list_query": list_query(request),
        },
        status=form.response_status,
    )
