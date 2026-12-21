"""Saved, complete vehicle trips and investigator-maintained person POIs."""

from contextlib import suppress
from uuid import UUID

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Exists, F, OuterRef
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST, require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required, wants_json
from core.analysis.catalogue import PER_PAGE, finding_queryset, finding_rows
from core.analysis.navigation import add_finding_returns
from core.evidence.citation_navigation import citation_link, citation_navigation_context
from core.models import AnalysisFindingSource
from geo.address_review_views import trip_address_review_url
from geo.map_navigation import (
    add_endpoint_returns,
    current_map_trip,
    map_query,
    trip_query,
)
from geo.map_tiles import map_tile_context
from geo.models import PointOfInterest
from geo.report_forms import TripMapForm
from geo.trip_day import trip_day
from geo.trip_geometry import (
    GEOMETRY_CHUNK_SIZE,
    TRIP_SOURCE_PAGE_SIZE,
    geometry_revision,
    source_positions,
)
from geo.trip_models import VehicleTrip
from geo.trip_processing import (
    _source_rows,
    format_trip,
    geometry_source_page,
    prepare_case_trips,
    trip_readiness,
)
from geo.trip_reports import saved_trip_report
from ui.live import render_live


def poi_map_data(request, case, query, return_query):
    pois = PointOfInterest.objects.filter(person__case=case).select_related("person")
    from core.case_search.discovery import discover

    results = discover(case, request.user, query, kind="poi", records=True)
    if query and not results.notice:
        pois = pois.filter(pk__in=results.records["poi"])
    page = Paginator(pois, 100).get_page(request.GET.get("poi_page"))
    points = []
    for index, poi in enumerate(page, start=page.start_index()):
        poi.number = f"P{index}"
        detail_args = (case.pk, poi.pk)
        poi.map_detail_url = reverse(
            "geo:poi_detail",
            args=detail_args,
            query=return_query | {"from_poi_list": "1"},
        )
        if poi.plottable:
            points.append(
                {
                    "number": poi.number,
                    "latitude": float(poi.latitude),
                    "longitude": float(poi.longitude),
                    "title": str(poi),
                    "poi": True,
                    "url": reverse(
                        "geo:poi_detail", args=detail_args, query=return_query
                    ),
                }
            )
    return page, points, results.notice


def _map_context(request, case, *, trip=None):
    context = case_context(case, request.user)
    if request.headers.get("X-Pandect-Live") == "1":
        return context
    query = request.GET.get("q", "")[:200].strip()
    if trip is None:
        filters = map_query(request.GET)
        return_query = {"from_map": "1"} | filters
        poi_route, poi_args = "geo:case_map", (case.pk,)
    else:
        filters = trip_query(request.GET)
        return_query = {"from_trip": trip.pk} | filters
        poi_route, poi_args = "geo:trip_detail", (case.pk, trip.pk)
    poi_page, points, notice = poi_map_data(request, case, query, return_query)
    return {
        **context,
        **map_tile_context(request, case),
        "poi_page": poi_page,
        "poi_search_notice": notice,
        "points": points,
        "poi_mapped_count": len(points),
        "query": query,
        "poi_clear_url": reverse(
            poi_route,
            args=poi_args,
            fragment="poi-list",
            query={
                key: value
                for key, value in filters.items()
                if key not in {"q", "poi_page"}
            },
        )
        if query
        else "",
        "poi_create_url": reverse(
            "geo:poi_create",
            args=(case.pk,),
            query=return_query,
        ),
    }


def _map_preview(request, case, trip, *, record=None, no_match=False):
    if not trip:
        return {"preview_no_match": no_match}
    watch_estimates = record and record.basis != "Reported coordinates"
    position_revision = geometry_revision(case, record) if watch_estimates else ""
    address_status = trip["address_status"]
    address_progress = trip["address_progress"]
    return {
        "selected_trip": trip,
        "geometry_url": trip["trip_url"],
        "geometry_request_url": reverse(
            "geo:trip_detail", args=(case.pk, trip["id"]), query=trip_query(request.GET)
        ),
        "address_pending": address_status in {"queued", "running"},
        "address_failed": address_status == "failed",
        "watch_estimates": watch_estimates,
        "geometry_state": f"{address_status}:{address_progress}:{position_revision}",
        "processing_url": reverse(
            "core:analysis:processing",
            args=(case.pk,),
            fragment="needs-attention-heading"
            if address_status == "failed"
            else "in-progress-heading",
        ),
    }


@product_login_required
@require_safe
def case_map(request, case_id):
    case = get_case(request.user, case_id)
    if request.GET.get("mode") == "day":
        return trip_day(request, case)
    form = TripMapForm(request.GET, case=case)
    params = map_query(request.GET)
    trip_report = None
    if form.is_valid():
        trip_report = saved_trip_report(
            case,
            vehicle_id=form.cleaned_data["vehicle_id"] or None,
            page=params.get("page"),
            gap_page=params.get("gap_page"),
            day_intervals=form.day_intervals,
        )
    summaries = trip_report["items"] if trip_report else []
    map_url = reverse("geo:case_map", args=(case.pk,))
    for summary in summaries:
        selected_params = params | {"preview": summary["id"]}
        if trip_report["page_obj"].number > 1:
            selected_params["page"] = trip_report["page_obj"].number
        summary["detail_url"] = reverse(
            "geo:trip_detail", args=(case.pk, summary["id"]), query=selected_params
        )
        summary["preview_url"] = reverse(
            "geo:case_map",
            args=(case.pk,),
            query=selected_params,
            fragment="map-heading",
        )
    day_trip = next(
        (trip for trip in summaries if trip["id"] == trip_report["day_trip_id"]),
        None,
    )
    no_match = bool(trip_report and trip_report["day_not_found"])
    selected = next(
        (trip for trip in summaries if trip["id"] == params.get("preview")), None
    )
    if selected is None and not no_match and not params.get("preview"):
        selected = day_trip or (summaries[0] if summaries else None)
    record = (
        next(
            (row for row in trip_report["page_obj"] if str(row.pk) == selected["id"]),
            None,
        )
        if selected
        else None
    )
    context = _map_context(request, case)
    if trip_report:
        context.update(
            pending=trip_report["processing_pending"],
            failed=trip_report["failed"],
            needs_prepare=trip_report["needs_prepare"],
        )
    else:
        context.update(pending=False, failed=False, needs_prepare=False)
    clear_keys = {"q", "poi_page"}
    if form["day"].value() and not form["vehicle_id"].errors:
        clear_keys.add("vehicle_id")
    context.update(
        **_map_preview(request, case, selected, record=record, no_match=no_match),
        form=form,
        map_url=map_url,
        day_view_url=reverse(
            "geo:case_map",
            args=(case.pk,),
            query={"mode": "day"}
            | {
                key: value
                for key, value in form.cleaned_data.items()
                if key in {"vehicle_id", "day"} and value
            },
        ),
        map_params=params,
        trip_pages_params={
            key: value for key, value in params.items() if key != "preview"
        },
        clear_trip_url=reverse(
            "geo:case_map",
            args=(case.pk,),
            query={key: value for key, value in params.items() if key in clear_keys},
        ),
        trip_report=trip_report,
        page_obj=trip_report["page_obj"] if trip_report else None,
        trips=summaries,
        day_trip=day_trip,
        import_locations_url=reverse(
            "geo:vehicle_import_upload",
            args=(case.pk,),
            query=params | {"from": "trips"},
        ),
        add_location_url=reverse(
            "core:evidence:create",
            args=(case.pk,),
            query=params | {"from": "trips", "kind": "vehicle-location"},
        ),
    )
    if wants_json(request):
        return JsonResponse(
            {
                "pending": context["pending"],
                "failed": context["failed"],
                "trip_count": trip_report["page_obj"].paginator.count
                if trip_report
                else 0,
            }
        )
    origin = reverse("geo:case_map", args=(case.pk,), query=params)
    for summary in summaries:
        add_endpoint_returns(
            summary, f"{origin}#trip-{summary['id']}", case.pk, "Back to trips"
        )
    return render_live(request, "geo/map.html", context)


def _trip_findings(case, sources, page_number):
    # Match the exact observation version cited by a finding, anywhere in the trip.
    matching_input = sources.filter(
        observation_id=OuterRef("evidence_id"), sha256=OuterRef("source_sha256")
    )
    citations = AnalysisFindingSource.objects.filter(
        case=case, kind="vehicle-location", finding_id=OuterRef("pk")
    ).filter(Exists(matching_input))
    findings = (
        finding_queryset(case, {"weak": "1"})
        .filter(Exists(citations))
        .annotate(run_id=F("result__run_id"), excerpt=F("preview"))
        .only("pk", "result_id", "item_index", "preview", "label", "weak")
    )
    page = Paginator(findings, PER_PAGE).get_page(page_number)
    page.object_list = finding_rows(case, page.object_list, show_weak=True)
    return page


@product_login_required
@require_GET
def trip_detail(request, case_id, trip_id):
    case = get_case(request.user, case_id)
    geometry = wants_json(request)
    live = request.headers.get("X-Pandect-Live") == "1"
    try:
        trip = current_map_trip(case, trip_id, geometry=geometry)
    except Http404:
        if geometry:
            raise
        params = map_query(request.GET)
        params.pop("preview", None)
        back_url = reverse(
            "geo:case_map", args=(case.pk,), query=params, fragment="trip-list"
        )
        if live:
            return render_live(
                request,
                "geo/trip_detail.html",
                {"detail": True, "trip_expired": True, "back_url": back_url},
            )
        if (
            not VehicleTrip.objects.filter(
                case=case,
                vehicle__case=case,
                kind="trip",
                evidence_state="active",
                pk=trip_id,
                generation__case=case,
                generation__vehicle_id=F("vehicle_id"),
                generation__state__case=case,
                generation__state__vehicle_id=F("vehicle_id"),
            )
            .exclude(
                generation__state__current_generation_id=F("generation_id"),
                generation__state__revision=F("generation__revision"),
            )
            .exists()
        ):
            raise
        messages.warning(
            request, "This trip changed. Choose from the current trips below."
        )
        return redirect(back_url)
    if geometry:
        cursor = request.GET.get("cursor", "0")
        if not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 18:
            return JsonResponse(
                {"message": "Choose a valid trip position."}, status=400
            )
        cursor = int(cursor)
        recheck = request.GET.get("recheck") == "1"
        if recheck and trip.source_count > GEOMETRY_CHUNK_SIZE:
            return JsonResponse({"message": "Load current trip positions."}, status=409)
        inputs = geometry_source_page(
            case, trip, 0 if recheck else cursor, GEOMETRY_CHUNK_SIZE + 1
        )
        if recheck:
            if any(
                item.snapshot.get("latitude") is None
                or item.snapshot.get("longitude") is None
                for item in inputs
            ):
                return JsonResponse(
                    {"message": "Load current trip positions."}, status=409
                )
            if request.GET.get("revision") != geometry_revision(
                case, trip, reported_only=True
            ):
                return JsonResponse(
                    {"message": "Trip positions changed. Reload the trip."}, status=409
                )
            return HttpResponse(status=204)
        has_next = len(inputs) > GEOMETRY_CHUNK_SIZE
        can_reuse = (
            cursor == 0
            and not has_next
            and all(
                item.snapshot.get("latitude") is not None
                and item.snapshot.get("longitude") is not None
                for item in inputs
            )
        )
        revision = geometry_revision(case, trip, reported_only=can_reuse)
        if request.GET.get("revision", revision) != revision:
            return JsonResponse(
                {"message": "Trip positions changed. Reload the trip."}, status=409
            )
        rows = source_positions(case, inputs[:GEOMETRY_CHUNK_SIZE])
        if not can_reuse and revision != geometry_revision(case, trip):
            return JsonResponse(
                {"message": "Trip positions changed. Reload the trip."}, status=409
            )
        source_query = trip_query(request.GET)
        return JsonResponse(
            {
                "trip_id": str(trip.pk),
                "revision": revision,
                "can_reuse": can_reuse,
                "positions": [
                    {
                        "position": row["position"]
                        if row["position_kind"] != "flagged"
                        else None,
                        "flag_position": row["position"]
                        if row["position_kind"] == "flagged"
                        else None,
                        "kind": row["position_kind"],
                        "connect": row["position_kind"] in {"reported", "estimate"},
                        "label": row["position_label"],
                        "reason": row["position_reason"],
                        "source_url": row["url"],
                        "url": trip_address_review_url(
                            case.pk,
                            row["assessment_id"],
                            trip.pk,
                            row["id"],
                            source_query,
                        )
                        if row["position_kind"] == "flagged"
                        else "",
                        "attribution": row["attribution"],
                        "speed_kmh": float(row["speed_kmh"])
                        if row["speed_kmh"] is not None
                        else None,
                    }
                    for row in rows
                ],
                "next_cursor": rows[-1]["ordinal"] if has_next else None,
                "source_count": trip.source_count,
            }
        )
    sources = _source_rows(case, trip)
    address_sources = sources.filter(snapshot__latitude=None)
    address_only = request.GET.get("view") == "estimates"
    page = Paginator(
        address_sources if address_only else sources, TRIP_SOURCE_PAGE_SIZE
    ).get_page(request.GET.get("sources_page"))
    context = _map_context(request, case, trip=trip)
    context.update(citation_navigation_context(request))
    source_rows = source_positions(case, list(page))
    source_query = trip_query(request.GET)
    if page.number > 1 or "sources_page" in source_query:
        source_query["sources_page"] = str(page.number)
    origin = reverse("geo:trip_detail", args=[case.pk, trip.pk], query=source_query)
    summary = format_trip(case, trip)
    add_endpoint_returns(
        summary, f"{origin}#trip-outcome-heading", case.pk, "Back to trip"
    )
    for row in source_rows:
        row["url"] = citation_link(
            row["url"],
            f"{origin}#trip-observation-{row['id']}",
            case.pk,
            "Back to trip",
        )
        if row.get("assessment_id"):
            row["assessment_url"] = trip_address_review_url(
                case.pk, row["assessment_id"], trip.pk, row["id"], source_query
            )
    has_address_sources = (
        bool(page.paginator.count) if address_only else address_sources.exists()
    )
    prepare_trip_query = trip_query(request.GET) | {"from_trip": trip.pk}
    needs_prepare = (
        has_address_sources
        and context["can_edit"]
        and trip_readiness(case, vehicle_id=trip.vehicle_id)["needs_prepare"]
    )
    back_params = map_query(request.GET)
    findings_page = _trip_findings(case, sources, request.GET.get("findings_page"))
    add_finding_returns(findings_page, origin, case.pk, detail_label="Back to trip")
    context.update(
        **_map_preview(request, case, summary, record=trip),
        back_url=reverse(
            "geo:case_map",
            args=(case.pk,),
            query=back_params,
            fragment=f"trip-{trip.pk}"
            if back_params.get("preview") == str(trip.pk)
            else "trip-list",
        ),
        findings_page=findings_page,
        source_page=page,
        source_rows=source_rows,
        has_address_sources=has_address_sources,
        has_poi_section=(
            context["can_edit"]
            or bool(request.GET.get("q", "").strip())
            or PointOfInterest.objects.filter(person__case=case).exists()
        ),
        prepare_vehicle_id=trip.vehicle_id if needs_prepare else None,
        prepare_trip_query=prepare_trip_query,
        recheck_generation=trip.generation_id
        if context["can_edit"]
        and not needs_prepare
        and trip.generation.geocode_status == "complete"
        and any(row.get("address_check_needed") for row in source_rows)
        else None,
        recheck_vehicle_id=trip.vehicle_id,
        address_only=address_only,
        detail=True,
    )
    return render_live(request, "geo/trip_detail.html", context)


@product_login_required
@require_POST
def prepare_trips(request, case_id):
    # The service repeats permission checks under the case lock before enqueueing.
    recovery = request.POST.get("expected_recovery")
    recheck_generation = request.POST.get("recheck_generation")
    try:
        case = get_case(request.user, case_id, edit=True)
        vehicle_id = request.POST.get("vehicle_id")
        if vehicle_id and not case.vehicles.filter(pk=vehicle_id).exists():
            raise Http404("Vehicle not found.")
        generations = prepare_case_trips(
            request.user,
            case_id,
            vehicle_ids=[vehicle_id] if vehicle_id else None,
            retry=request.POST.get("retry") == "1",
            expected_recovery=recovery,
            recheck_generation=recheck_generation,
        )
    except ValidationError as error:
        if wants_json(request):
            return JsonResponse({"message": " ".join(error.messages)}, status=400)
        messages.error(request, " ".join(error.messages))
    else:
        queued = any(
            item.status == "queued" or item.geocode_status == "queued"
            for item in generations
        )
        if wants_json(request):
            return JsonResponse({"queued": queued})
        if recovery and not queued:
            messages.warning(request, "No work was queued. Review the current status.")
        else:
            messages.success(
                request,
                "Trip address checks requested. Refresh to see progress."
                if recheck_generation
                else "Trip preparation requested. Refresh to see progress.",
            )
    if recovery is not None:
        return redirect(
            reverse("core:analysis:processing", args=(case_id,), query=request.GET)
        )
    from_trip = request.GET.get("from_trip", "")
    if vehicle_id and len(from_trip) == 36:
        with suppress(ValueError, Http404):
            trip = current_map_trip(case, UUID(from_trip))
            if str(trip.vehicle_id) == vehicle_id:
                return redirect(
                    reverse(
                        "geo:trip_detail",
                        args=(case_id, trip.pk),
                        query=trip_query(request.GET),
                        fragment="trip-list" if recheck_generation else "",
                    )
                )
    return redirect(
        reverse("geo:case_map", args=(case_id,), query=map_query(request.GET))
    )


@product_login_required
@require_GET
def trip_citation(request, case_id, trip_id):
    from geo.trip_citations import citation_fields, citation_inputs, citation_trips
    from geo.trip_processing import format_source

    case = get_case(request.user, case_id)
    trip = get_object_or_404(citation_trips(case, retained=True), pk=trip_id)
    inputs = citation_inputs(case, trip)
    if not inputs:
        raise Http404("The cited observations are unavailable.")
    return render(
        request,
        "geo/trip_citation.html",
        case_context(case, request.user)
        | {
            "trip": trip,
            "fields": citation_fields(trip, inputs),
            "sources": [format_source(case, item) for item in inputs],
        },
    )
