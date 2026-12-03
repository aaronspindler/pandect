"""Shared, paginated presentation of complete processed vehicle trips."""

from contextlib import contextmanager, nullcontext

from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Q

from core.evidence.queries import scoped_evidence
from geo.trip_models import VehicleTripGeneration
from geo.trip_processing import (
    current_generations,
    format_trips,
    saved_trips,
    trip_readiness,
)

DAY_PAGE_SIZE = 12


@contextmanager
def _read_snapshot():
    snapshot = connection.get_autocommit()
    with transaction.atomic() if snapshot else nullcontext():
        if snapshot:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
        yield snapshot


def saved_trip_day(case, *, vehicle_id, day_bounds, page):
    start, end = day_bounds
    with _read_snapshot():
        trips = saved_trips(case, vehicle_id=vehicle_id).order_by("start_at", "pk")
        # A timezone can skip an entire calendar day.
        trips = (
            trips.filter(end_at__gte=start, start_at__lt=end)
            if start < end
            else trips.none()
        )
        page_obj = Paginator(trips, DAY_PAGE_SIZE).get_page(page)
        page_obj.object_list = format_trips(case, page_obj)
        return page_obj


def saved_trip_report(
    case,
    *,
    vehicle_id=None,
    start=None,
    end=None,
    page=None,
    page_size=25,
    gap_page=1,
    day_bounds=None,
):
    with _read_snapshot() as snapshot:
        validated = current_generations(case, vehicle_id=vehicle_id)
        generation_metrics = list(validated.values_list("pk", "metrics"))
        generations = validated
        if snapshot:
            # These exact source checks remain valid for the whole read snapshot.
            generations = VehicleTripGeneration.objects.filter(
                case=case, pk__in=[key for key, _ in generation_metrics]
            )
        report = _report(
            case,
            generations,
            generation_metrics,
            vehicle_id=vehicle_id,
            start=start,
            end=end,
            page=page,
            page_size=page_size,
            gap_page=gap_page,
            day_bounds=day_bounds,
        )
        if snapshot:
            # Only the materialized page belongs to this snapshot.
            for key, kind in (("page_obj", "trip"), ("gap_page_obj", "gap")):
                report[key].paginator.object_list = saved_trips(
                    case, start=start, end=end, kind=kind, generations=validated
                )
        return report


def _report(
    case,
    generations,
    generation_metrics,
    *,
    vehicle_id,
    start,
    end,
    page,
    page_size,
    gap_page,
    day_bounds,
):
    trips = saved_trips(case, start=start, end=end, generations=generations)
    jump_requested = day_bounds is not None and not page
    anchor = None
    if day_bounds is not None:
        day_start, next_day = day_bounds
        if day_start < next_day:
            anchor = (
                trips.filter(start_at__lt=next_day, end_at__gte=day_start)
                .values("start_at", "pk")
                .first()
            )
        if anchor and jump_requested:
            preceding = trips.filter(
                Q(start_at__gt=anchor["start_at"])
                | Q(start_at=anchor["start_at"], pk__lt=anchor["pk"])
            ).count()
            page = preceding // page_size + 1
    page_obj = Paginator(trips, page_size).get_page(page)
    observations = missing_times = conflicts = incomparable = 0
    for _, metrics in generation_metrics:
        counts = metrics.get("active", {})
        observations += counts.get("observations", 0)
        missing_times += counts.get("missing_times", 0)
        conflicts += counts.get("conflicts", 0)
        incomparable += counts.get("incomparable", 0)
    sources = scoped_evidence(case, "vehicle-location").filter(is_archived=False)
    if vehicle_id:
        sources = sources.filter(vehicle_id=vehicle_id)
    pending = sources.exclude(vehicle_id__in=generations.values("vehicle_id")).exists()
    readiness = trip_readiness(case, vehicle_id=vehicle_id, complete=generations)
    gaps = saved_trips(case, start=start, end=end, kind="gap", generations=generations)
    gap_page_obj = Paginator(gaps, 25).get_page(gap_page)
    warnings = []
    if pending:
        warnings.append(
            "Some vehicle trips are being prepared or need attention in Processing."
        )
    if missing_times:
        warnings.append(
            f"{missing_times} observations without a recorded time cannot form trips."
        )
    if conflicts:
        warnings.append(f"{conflicts} conflicting same-time positions split trips.")
    if incomparable:
        warnings.append(
            f"{incomparable} position changes cannot be compared and split trips."
        )
    return {
        "summary": (
            f"{page_obj.paginator.count} possible "
            f"trip{'s' if page_obj.paginator.count != 1 else ''}"
        ),
        "items": format_trips(case, page_obj),
        "page_obj": page_obj,
        "day_trip_id": str(anchor["pk"]) if anchor and jump_requested else "",
        "day_not_found": day_bounds is not None and not anchor,
        "gaps": format_trips(case, gap_page_obj),
        "gap_page_obj": gap_page_obj,
        "warnings": warnings,
        "pending": pending,
        "processing_pending": readiness["pending"],
        "failed": readiness["failed"],
        "needs_prepare": readiness["needs_prepare"],
        "vehicle_id": vehicle_id,
        "coverage": (
            f"Processed from {observations} observations "
            "in complete vehicle histories. "
            "Times reflect reported observations."
        ),
        "metrics": {
            "Possible trips": page_obj.paginator.count,
            "Vehicles in selection": len(generation_metrics),
            "Matching records": observations,
            "Selected records": observations,
            "Missing observation time": missing_times,
            "Coverage gaps": gap_page_obj.paginator.count,
            "Truncated": False,
        },
    }
