"""Reopen saved trips and follow their verified intervals."""

import re
from datetime import datetime, timedelta

from django.urls import reverse

from core.evidence.source_clocks import is_date_only_message
from geo.trip_citations import citation_fields, citation_inputs, citation_trips

from . import corpus


def _material(case, trip, start, size):
    inputs = citation_inputs(case, trip)
    if not inputs:
        return None
    ranges = []
    fields = citation_fields(trip, inputs)
    suffix = corpus.lines(fields, value_ranges=ranges)
    # The last line describes the uncertainty common to every inferred trip.
    if fields[-1][0] == "Interpretation":
        ranges.pop()
    material = corpus.make_material(
        "trip",
        "possible-trip",
        None,
        trip,
        [corpus.dependency("vehicle-location", item.observation_id) for item in inputs],
        f"Saved possible trip · {trip.vehicle}",
        reverse("geo:trip_citation", args=(case.pk, trip.pk)),
        version=[
            str(trip.generation_id),
            trip.generation.method_version,
            [[str(item.pk), item.sha256] for item in inputs],
        ],
        suffix=suffix,
        value_ranges=ranges,
        start=start,
        size=size,
    )
    material.locator["start_at"] = trip.start_at.isoformat()
    material.locator["end_at"] = trip.end_at.isoformat()
    return material


def read_trip_material(case, trip_id, start, size, *, through=None):
    trips = citation_trips(case, retained=True).filter(pk=trip_id)
    if through:
        trips = trips.filter(generation__finished_at__lte=through)
    trip = trips.first()
    return _material(case, trip, start, size) if trip else None


def trip_links(case, locator, question, through, filters):
    """Follow a verified interval to its endpoints and nearby timed messages."""
    from .search_scope import scope_rows

    inputs = locator["dependencies"]
    for source in (inputs[0], inputs[-1]):
        yield "original", source["kind"], source["id"]
    if re.search(r"\b(?:messages?|texts?|chats?|conversations?)\b", question, re.I):
        messages = scope_rows(
            corpus.rows(case, "original", "text-message", False, through),
            case,
            "original",
            "text-message",
            filters,
        ).exclude(is_date_only_message(case))
        for field in ("start_at", "end_at"):
            stamp = datetime.fromisoformat(locator[field])
            matching = messages.filter(
                occurred_at__gte=stamp - timedelta(hours=1),
                occurred_at__lte=stamp + timedelta(hours=1),
            )
            nearest = []
            for lookup, order in (("gte", "occurred_at"), ("lt", "-occurred_at")):
                row = (
                    matching.filter(**{f"occurred_at__{lookup}": stamp})
                    .order_by(order, "pk")
                    .values_list("occurred_at", "pk")
                    .first()
                )
                if row:
                    nearest.append((abs(row[0] - stamp), row[1]))
            if nearest:
                yield "original", "text-message", str(min(nearest)[1])
    else:
        for source in inputs[1:-1]:
            yield "original", source["kind"], source["id"]
