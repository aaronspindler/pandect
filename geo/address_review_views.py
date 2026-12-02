"""Inspect and acknowledge a case's retained trip address comparison."""

from collections import defaultdict
from urllib.parse import parse_qsl, urlencode
from uuid import UUID

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.navigation import finding_url
from geo.address_assessments import (
    active_assessment_sources,
    current_address_assessments,
)
from geo.assessment_models import TripAddressAssessment
from geo.map_navigation import trip_query
from geo.trip_geometry import TRIP_SOURCE_PAGE_SIZE
from geo.trip_models import VehicleTripSource
from geo.trip_processing import current_observation_trip_memberships

REVIEW_OUTCOMES = ("flagged", "unmapped")


def _origin_query(trip_id, observation_id, filters):
    params = {"from_trip": trip_id, "from_observation": observation_id}
    if filters:
        params["return_trip"] = urlencode(filters)
    return params


def trip_address_review_url(
    case_id, assessment_id, trip_id, observation_id, query=None
):
    filters = trip_query({key: str(value) for key, value in (query or {}).items()})
    return reverse(
        "geo:trip_address_review",
        args=(case_id, assessment_id),
        query=_origin_query(trip_id, observation_id, filters),
    )


def _trip_links(case, observation_vehicles, filters, *, preferred_trip=None):
    prior = VehicleTripSource.objects.filter(
        case=case,
        trip_id=OuterRef("trip_id"),
        ordinal__lt=OuterRef("ordinal"),
        input__case=case,
        input__generation_id=F("trip__generation_id"),
        input__observation__is_archived=False,
    ).order_by()
    if filters.get("view") == "estimates":
        prior = prior.filter(input__snapshot__latitude=None)
    prior = prior.values("trip_id").annotate(total=Count("pk")).values("total")
    memberships = (
        current_observation_trip_memberships(
            case, observation_vehicles, vehicle_ids=set(observation_vehicles.values())
        )
        .annotate(preceding=Subquery(prior))
        .values_list("input__observation_id", "trip_id", "preceding")
    )
    matches = defaultdict(dict)
    for observation_id, trip_id, preceding in memberships:
        matches[observation_id][trip_id] = preceding
    links = {}
    for observation_id, trips in matches.items():
        if preferred_trip in trips:
            trip_id = preferred_trip
        elif len(trips) == 1:
            trip_id = next(iter(trips))
        else:
            continue
        params = {"view": filters["view"]} if "view" in filters else {}
        if trip_id == preferred_trip:
            params.update(filters)
        if params.get("vehicle_id") not in (
            None,
            str(observation_vehicles[observation_id]),
        ):
            params.pop("vehicle_id")
        page = (trips[trip_id] or 0) // TRIP_SOURCE_PAGE_SIZE + 1
        if page > 1 or "sources_page" in params:
            params["sources_page"] = str(page)
        url = reverse(
            "geo:trip_detail",
            args=(case.pk, trip_id),
            query=params,
            fragment=f"trip-observation-{observation_id}",
        )
        links[observation_id] = (trip_id, url, params)
    return links


def _review_origin(case, sources, query):
    encoded = query.get("return_trip", "")
    if (
        len(query.get("from_trip", "")) != 36
        or len(query.get("from_observation", "")) != 36
        or len(encoded) > 3000
    ):
        return None
    try:
        trip_id = UUID(query["from_trip"])
        observation_id = UUID(query["from_observation"])
        filters = trip_query(dict(parse_qsl(encoded, max_num_fields=10)))
    except ValueError:
        return None
    vehicle_id = (
        sources.filter(observation_id=observation_id)
        .values_list("observation__vehicle_id", flat=True)
        .first()
    )
    if vehicle_id is None:
        return None
    link = _trip_links(
        case, {observation_id: vehicle_id}, filters, preferred_trip=trip_id
    ).get(observation_id)
    if link is None or link[0] != trip_id:
        return None
    _, back_url, params = link
    return trip_id, back_url, params, _origin_query(trip_id, observation_id, params)


@product_login_required
@require_safe
def detail(request, case_id, assessment_id):
    case = get_case(request.user, case_id)
    assessment = get_object_or_404(
        TripAddressAssessment.objects.select_related("lookup", "reviewed_by"),
        pk=assessment_id,
        case=case,
        lookup__case=case,
        lookup__run__case=case,
    )
    sources = (
        active_assessment_sources(case)
        .filter(assessment=assessment)
        .select_related("observation")
        .order_by("observation__observed_at", "observation_id")
    )
    source_page = Paginator(sources, 25).get_page(request.GET.get("page"))
    if not source_page.paginator.count:
        raise Http404("Address check not found.")
    observations = [source.observation for source in source_page]
    origin = _review_origin(case, sources, request.GET)
    trip_id, back_url, filters, query = origin or (
        None,
        reverse(
            "core:analysis:processing", args=(case.pk,), fragment="pending-heading"
        ),
        {},
        {},
    )
    links = _trip_links(
        case,
        {item.pk: item.vehicle_id for item in observations},
        filters,
        preferred_trip=trip_id,
    )
    if source_page.number > 1:
        query["page"] = source_page.number
    context = case_context(case, request.user)
    current = current_address_assessments(case, assessment_id=assessment.pk).exists()
    return render(
        request,
        "geo/address_review.html",
        context
        | {
            "nav_section": "trips" if origin else "processing",
            "back_url": back_url,
            "back_label": "Back to trip" if origin else "Back to Processing",
            "review_url": reverse(
                "geo:mark_trip_address_reviewed",
                args=(case.pk, assessment.pk),
                query=query,
            ),
            "assessment": assessment,
            "source_page": source_page,
            "source_rows": [
                (item, links.get(item.pk, (None, ""))[1]) for item in observations
            ],
            "lookup_url": finding_url(
                case.pk,
                assessment.lookup.run_id,
                assessment.details.get(
                    "candidate_finding_index", assessment.finding_index
                ),
                show_weak=True,
            ),
            "current": current,
            "can_mark_reviewed": (
                context["can_edit"]
                and current
                and assessment.outcome in REVIEW_OUTCOMES
                and assessment.reviewed_at is None
            ),
        },
    )


@product_login_required
@require_POST
@transaction.atomic
def mark_reviewed(request, case_id, assessment_id):
    case = get_case(request.user, case_id, edit=True, lock=True)
    assessment = get_object_or_404(
        TripAddressAssessment.objects.filter(
            case=case, lookup__case=case, lookup__run__case=case
        ),
        pk=assessment_id,
    )
    sources = active_assessment_sources(case).filter(assessment=assessment)
    origin = _review_origin(case, sources, request.GET)
    if (
        not current_address_assessments(case, assessment_id=assessment.pk)
        .filter(outcome__in=REVIEW_OUTCOMES)
        .exists()
    ):
        destination = "from the trip" if origin else "in Processing"
        messages.warning(
            request, f"This check changed. Open the current check {destination}."
        )
        if origin:
            return redirect(origin[1])
        return redirect("core:analysis:processing", case_id=case.pk)
    if assessment.reviewed_at is None:
        assessment.reviewed_at = timezone.now()
        assessment.reviewed_by = request.user
        assessment.save(update_fields=("reviewed_at", "reviewed_by"))
        messages.success(request, "Address check marked reviewed.")
    query = origin[3] if origin else {}
    page = request.GET.get("page", "")
    if len(page) <= 9 and page.isascii() and page.isdecimal():
        query["page"] = page
    return redirect(
        reverse("geo:trip_address_review", args=(case.pk, assessment.pk), query=query)
    )
