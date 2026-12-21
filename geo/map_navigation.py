"""Keep case map and trip navigation scoped to current records and filters."""

from urllib.parse import parse_qsl, urlencode
from uuid import UUID

from django.http import Http404
from django.urls import reverse

from core.evidence.citation_navigation import citation_link
from core.evidence.navigation import (
    intake_params,
    intake_return_query,
    intake_return_url,
)
from geo.trip_models import VehicleTrip
from geo.trip_processing import geometry_trips, saved_trips


def add_endpoint_returns(trip, origin, case_id, label):
    """Link both observation readers back to their displayed trip."""
    for edge in (trip["start"], trip["end"]):
        edge["url"] = citation_link(edge["url"], origin, case_id, label)


def current_map_trip(case, trip_id, *, geometry=False):
    if geometry and (trip := geometry_trips(case).filter(pk=trip_id).first()):
        return trip
    try:
        return saved_trips(case).get(pk=trip_id)
    except VehicleTrip.DoesNotExist as error:
        raise Http404(
            "This trip changed. Open the map to see the current trips."
        ) from error


def poi_list_query(values):
    params = {}
    if query := values.get("q", "").strip()[:200]:
        params["q"] = query
    for key in ("page", "poi_page"):
        page = values.get(key, "")
        if page.isascii() and page.isdecimal() and len(page) <= 9:
            params[key] = page
    return params


def map_query(values):
    params = poi_list_query(values)
    if values.get("mode") == "day":
        params["mode"] = "day"
    for key in ("vehicle_id", "preview"):
        value = values.get(key, "")
        if len(value) == 36:
            try:
                params[key] = str(UUID(value))
            except ValueError:
                pass
    day = values.get("day", "")
    if 0 < len(day) <= 10:
        params["day"] = day
    gap_page = values.get("gap_page", "")
    if gap_page.isascii() and gap_page.isdecimal() and len(gap_page) <= 9:
        params["gap_page"] = gap_page
    return params


def trip_query(values):
    params = map_query(values)
    for key in ("sources_page", "findings_page"):
        page = values.get(key, "")
        if page.isascii() and page.isdecimal() and len(page) <= 9:
            params[key] = page
    if values.get("view") == "estimates":
        params["view"] = "estimates"
    return params


def trip_intake_params(case, values, *, encoded=False):
    """Validate the optional Trips origin independently of import pagination."""
    if encoded:
        raw = values.get("return_trips")
        if raw is None or len(raw) > 2500:
            return None
        try:
            values = dict(parse_qsl(raw, max_num_fields=10))
        except ValueError:
            return None
    elif values.get("from") != "trips":
        return None
    params = map_query(values)
    if (vehicle_id := params.get("vehicle_id")) and not case.vehicles.filter(
        pk=vehicle_id
    ).exists():
        params.pop("vehicle_id")
    return params


def import_trips_return_query(params):
    return None if params is None else {"return_trips": urlencode(params)}


def prerequisite_return(request, case, record):
    """Resume only a known same-case form after adding its missing record."""
    task = request.GET.get("add_for")
    if not task:
        return ""
    name = record._meta.model_name
    if task == "poi" and name == "person":
        route = "geo:poi_create"
        params = trip_query(request.GET)
        for field in ("from_map", "from_trip", "latitude", "longitude"):
            if value := request.GET.get(field):
                params[field] = value[:36]
    elif task == f"{name}-location":
        route = "core:evidence:create"
        params = intake_params(request)
        params["kind"] = task
        if name == "vehicle" and request.GET.get("from") == "trips":
            params.update({"from": "trips", **trip_intake_params(case, request.GET)})
    else:
        return ""
    if not record._state.adding:
        params[name] = str(record.pk)
    return reverse(route, args=[case.pk], query=params)


def vehicle_import_origin(case, values):
    """Carry vehicle-list state separately from the import's own pagination."""
    if values.get("from") == "intake" or "return_intake" in values:
        return intake_return_query(values, uploading=values.get("from") == "intake")
    params = {}
    vehicle_id = values.get("vehicle", "")
    if vehicle_id:
        with_id = map_query({"vehicle_id": vehicle_id}).get("vehicle_id")
        if with_id and case.vehicles.filter(pk=with_id).exists():
            params["vehicle"] = with_id
    elif values.get("from") == "vehicles":
        params["from"] = "vehicles"
    raw = values.get("return_vehicles", "")
    if params and raw and len(raw) <= 2500:
        try:
            filters = poi_list_query(dict(parse_qsl(raw, max_num_fields=2)))
        except ValueError:
            return params
        filters.pop("poi_page", None)
        if filters:
            params["return_vehicles"] = urlencode(filters)
    return params


def vehicle_import_back(case, origin):
    if "return_intake" in origin:
        return intake_return_url(case.pk, origin), "Back to Add evidence"
    filters = dict(parse_qsl(origin.get("return_vehicles", "")))
    if vehicle_id := origin.get("vehicle"):
        return reverse(
            "vehicle:detail", args=[case.pk, vehicle_id], query=filters
        ), "Back to vehicle"
    return reverse("vehicle:list", args=[case.pk], query=filters), "Back to vehicles"
