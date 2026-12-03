"""Keep case map and trip navigation scoped to current records and filters."""

from urllib.parse import parse_qsl, urlencode
from uuid import UUID

from django.http import Http404

from geo.trip_models import VehicleTrip
from geo.trip_processing import geometry_trips, saved_trips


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
