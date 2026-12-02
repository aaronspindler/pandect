"""Location results use the recorded positions and measurements on the page."""

from math import cos, radians

from core.analysis.presentation import prioritize_measurements, table_rows
from geo.coordinates import WEB_MERCATOR_MAX_LATITUDE

PRIMARY_FIELDS = {
    "journey_claims": (
        "Claim status",
        "Claim passage",
        "Claimed subject",
        "Claimed subjects",
        "Observation subject",
        "Claimed place",
        "Recorded place",
        "Window start",
        "Window end",
        "Observed at",
        "Interpreted position",
        "Comparison radius (m)",
    ),
    "normalize_addresses": ("Original", "Normalized", "Unit", "Matching observations"),
    "location_quality": (
        "Event time",
        "Receipt time",
        "Position origin",
        "Address",
        "Reviewed derivative coordinates",
    ),
    "spatial_groups": (
        "Anchor latitude",
        "Anchor longitude",
        "Member observations",
        "Observations",
    ),
    "proximity": (
        "Distance estimate (m)",
        "Distance (m)",
        "Spatial relation",
        "Classification",
        "Position origin",
    ),
    "candidate_visits": (
        "First observed",
        "Last observed",
        "Observed span (seconds)",
        "Samples",
        "Candidate visits",
    ),
    "candidate_trips": (
        "First observed",
        "Last observed",
        "Elapsed seconds",
        "Observed straight-segment sum (m)",
        "Largest sampling interval (seconds)",
    ),
    "movement_routines": (
        "Candidate journeys",
        "Observed recurrence comparison",
        "Period A pair journeys",
        "Period B pair journeys",
        "Selected timed observations",
        "Usable timed positions",
    ),
    "colocation": (
        "Distance estimate (m)",
        "Time difference (seconds)",
        "First event time",
        "Second event time",
    ),
    "travel_discrepancies": (
        "First observed",
        "Last observed",
        "Elapsed seconds",
        "Distance estimate (m)",
        "Required average km/h",
    ),
    "location_conflicts": (
        "Address",
        "Event time",
        "Position origin",
        "Distance from first selected observation (m)",
        "Time difference from first selected observation (seconds)",
    ),
    "geocode_locations": ("Address", "Latitude", "Longitude", "Granularity"),
    "geographic_context": (
        "Spatial relation",
        "Approximate distance (m)",
        "Reference snapshot",
    ),
}


def _lookup_group(item):
    values = item.get("values", {})
    direction, query = values.get("Lookup direction"), values.get("Lookup query")
    lookup_time = values.get("Lookup time")
    source_ids = item.get("source_ids", ())
    if (
        direction not in ("search", "reverse")
        or not isinstance(query, str)
        or not query
        or not isinstance(lookup_time, str)
        or not lookup_time
        or not source_ids
    ):
        return None
    return direction, query, lookup_time, tuple(source_ids)


def present(operation, items, formatter):
    for item in items:
        prioritize_measurements(
            item, "Subject association", *PRIMARY_FIELDS[operation], "Gap seconds"
        )
        if (
            operation in {"colocation", "travel_discrepancies"}
            and len(item["sources"]) == 2
        ):
            item["comparison_sources"] = item["sources"]
    if operation == "geocode_locations" and len(items) > 1:
        groups = {}
        for index, item in enumerate(items):
            lookup = _lookup_group(item)
            if lookup is None:
                groups[index] = {"items": [item]}
                continue
            direction, query, _, _ = lookup
            title = "Address lookup" if direction == "search" else "Reverse lookup"
            group = groups.setdefault(
                lookup, {"title": f"{title} · {query}", "items": []}
            )
            group["items"].append(item)
        return list(groups.values())
    return [{"items": items, "compare": operation == "location_conflicts"}]


def _plot_positions(coordinates):
    """Fit a north-up local position plot while keeping one scale on both axes."""
    latitudes, longitudes = zip(*coordinates, strict=True)
    low_lat, high_lat = min(latitudes), max(latitudes)
    mid_lat = (low_lat + high_lat) / 2
    lon_scale = cos(radians(mid_lat))
    origin_lon = longitudes[0]
    east = [
        ((longitude - origin_lon + 180) % 360 - 180) * lon_scale
        for longitude in longitudes
    ]
    low_east, high_east = min(east), max(east)
    mid_east = (low_east + high_east) / 2
    degrees_per_pixel = max((high_east - low_east) / 540, (high_lat - low_lat) / 120)
    if not degrees_per_pixel:
        return [(300, 90)] * len(coordinates)
    return [
        (
            300 + (x - mid_east) / degrees_per_pixel,
            90 - (y - mid_lat) / degrees_per_pixel,
        )
        for x, y in zip(east, latitudes, strict=True)
    ]


def map_points(operation, items):
    points = {}
    for item in items:
        for source in item["sources"]:
            if source["coordinates"] is not None:
                reviewed = source["coordinate_label"] == "Address estimate"
                points[source["id"]] = (
                    source["coordinates"],
                    source["label"],
                    source["url"]
                    if reviewed
                    else source["original_url"] or source["url"],
                    "reviewed" if reviewed else "reported",
                )
            if source["reviewed_coordinates"] is not None:
                points[(source["id"], "reviewed")] = (
                    source["reviewed_coordinates"],
                    source["label"],
                    source["url"],
                    "reviewed",
                )
        if operation == "geocode_locations":
            values = item.get("values", {})
            lat, lon = values.get("latitude"), values.get("longitude")
            if (
                type(lat) in (int, float)
                and type(lon) in (int, float)
                and -90 <= lat <= 90
                and -180 <= lon <= 180
            ):
                points[item["index"]] = (
                    (lat, lon),
                    values.get("address") or item["label"],
                    item["url"],
                    "reviewed" if item.get("estimate_in_use") else "candidate",
                )
    if not points:
        return []
    positions = _plot_positions([entry[0] for entry in points.values()])
    return [
        {
            "latitude": lat,
            "longitude": lon,
            "plottable": abs(lat) <= WEB_MERCATOR_MAX_LATITUDE,
            "x": x,
            "y": y,
            "label": label,
            "url": url,
            "kind": kind,
        }
        for ((lat, lon), label, url, kind), (x, y) in zip(
            points.values(), positions, strict=True
        )
    ]


def report_table(data, name):
    items = sorted(data["items"], key=lambda item: item["values"]["Observed at (UTC)"])
    columns = (
        ("Observation", ("Vehicle", "Observed at (UTC)", "Address", "CSV row")),
        ("Movement", ("Reported speed (km/h)", "Raw heading", "Raw trigger"))
        if name == "vehicle-speed"
        else (
            "Timing and coverage",
            (
                "Received at (UTC)",
                "Receipt minus event (seconds)",
                "Interval since preceding timed observation (seconds)",
            ),
        ),
    )
    return [{"items": items, "columns": table_rows(items, columns)}]
