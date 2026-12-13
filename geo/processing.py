"""Vehicle import, trip and address work for case activity and Processing."""

from collections import Counter

from django.core.paginator import Paginator
from django.db.models import Count, F, Q

from core.analysis.navigation import ProcessingPage
from core.analysis.processing_sections import (
    ACTIVE_RUNS,
    COMPLETED_PREVIEW_LIMIT,
    NEEDS_ATTENTION_LIMIT,
    WorkSection,
    active_by_status,
    failure_preview,
    status_counts,
)
from geo.address_assessments import current_address_assessments
from geo.models import VehicleLocationImport, VehicleTripGeneration
from geo.trip_processing import latest_generations

VEHICLE_REVIEW = Q(status__in=("pending", "review"), document__is_archived=False)
VEHICLE_FAILURE = Q(status="failed", document__is_archived=False)
ADDRESS_REVIEW = Q(outcome__in=("flagged", "unmapped"), reviewed_at__isnull=True)
ADDRESS_FAILURE = Q(outcome="failed")
ADDRESS_PENDING = Q(outcome="queued")


def trip_stage(*statuses):
    return Q(status__in=statuses) | Q(status="complete", geocode_status__in=statuses)


ACTIVE_TRIPS = trip_stage(*ACTIVE_RUNS)
FAILED_TRIPS = trip_stage("failed")


def current_trip(case):
    return Q(pk__in=latest_generations(case).values("pk"))


def case_imports(case):
    return VehicleLocationImport.objects.filter(case=case, document__case=case)


def case_trip_generations(case):
    return VehicleTripGeneration.objects.filter(
        case=case,
        vehicle__case=case,
        state__case=case,
        state__vehicle_id=F("vehicle_id"),
    )


def _trip_counts(trips):
    counts = Counter()
    trip_counts = (
        trips.values_list("status", "geocode_status")
        .annotate(count=Count("*"))
        .order_by()
    )
    for status, geocode_status, count in trip_counts:
        if status == "complete" and geocode_status in (*ACTIVE_RUNS, "failed"):
            status = geocode_status
        counts[status] += count
    return counts


def vehicle_import_work(request, case, history_page):
    imports = case_imports(case).select_related("document")
    imports = imports.only(
        "id",
        "document__title",
        "document__is_archived",
        "status",
        "phase",
        "created_at",
        "processed_rows",
        "row_count",
    )
    imports_awaiting_action = imports.filter(VEHICLE_REVIEW)
    import_reviews = list(imports_awaiting_action[:6])
    failed_imports, failure_count = failure_preview(imports.filter(VEHICLE_FAILURE))
    showing_import_reviews = request.GET.get("imports") == "review"
    history_imports = (
        imports_awaiting_action
        if showing_import_reviews
        else imports.exclude(Q(status__in=ACTIVE_RUNS) | VEHICLE_REVIEW)
    )
    completed_imports = imports.filter(status="complete")
    import_history = history_page(
        history_imports, ProcessingPage.IMPORTS, 25, completed=completed_imports
    )
    return WorkSection(
        active_by_status(imports),
        status_counts(imports),
        failure_count,
        {
            "vehicle_review_count": imports_awaiting_action.count(),
            "completed_imports": completed_imports[:COMPLETED_PREVIEW_LIMIT],
            "import_reviews": import_reviews[:5],
            "more_import_reviews": len(import_reviews) > 5,
            "showing_import_reviews": showing_import_reviews,
            "failed_imports": failed_imports,
            "more_failed_imports": failure_count > NEEDS_ATTENTION_LIMIT,
            "import_history": import_history,
        },
    )


def trip_work(case, history_page):
    latest = current_trip(case)
    trip_generations = (
        case_trip_generations(case)
        .select_related("vehicle")
        .defer("cursor", "carry", "metrics")
        .annotate(is_latest=latest)
    )
    history_trips = trip_generations.exclude(ACTIVE_TRIPS)
    completed_trips = history_trips.filter(status="complete").exclude(FAILED_TRIPS)
    trip_history = history_page(
        history_trips,
        ProcessingPage.TRIPS,
        completed=completed_trips,
        failed=FAILED_TRIPS,
    )
    failed_trips, failure_count = failure_preview(
        trip_generations.filter(FAILED_TRIPS, latest)
    )
    return WorkSection(
        {status: trip_generations.filter(trip_stage(status)) for status in ACTIVE_RUNS},
        _trip_counts(trip_generations),
        failure_count,
        {
            "completed_trips": completed_trips[:COMPLETED_PREVIEW_LIMIT],
            "failed_trips": failed_trips,
            "more_failed_trips": failure_count > NEEDS_ATTENTION_LIMIT,
            "trip_history": trip_history,
        },
    )


def address_work(request, case):
    address_assessments = current_address_assessments(case).order_by(
        "-updated_at", "pk"
    )
    address_counts = address_assessments.filter(
        ADDRESS_REVIEW | ADDRESS_FAILURE | ADDRESS_PENDING
    ).aggregate(
        review=Count("pk", filter=ADDRESS_REVIEW),
        failed=Count("pk", filter=ADDRESS_FAILURE),
        queued=Count("pk", filter=ADDRESS_PENDING),
    )
    review_pages = Paginator(address_assessments.filter(ADDRESS_REVIEW), 5)
    failure_pages = Paginator(address_assessments.filter(ADDRESS_FAILURE), 5)
    # Reuse the grouped totals for both page bounds and the overview.
    review_pages.count = address_counts["review"]
    failure_pages.count = address_counts["failed"]
    address_reviews = review_pages.get_page(
        request.GET.get(ProcessingPage.ADDRESS_REVIEWS)
    )
    address_failures = failure_pages.get_page(
        request.GET.get(ProcessingPage.ADDRESS_FAILURES)
    )
    address_pending_count = address_counts["queued"]
    return address_reviews, address_failures, address_pending_count
