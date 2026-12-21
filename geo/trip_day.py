"""Browse one local calendar day of current, source-linked possible trips."""

from datetime import timedelta

from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from cases.permissions import case_context
from geo.map_navigation import add_endpoint_returns, map_query
from geo.map_tiles import map_tile_context
from geo.report_forms import TripMapForm, trip_day_intervals
from geo.trip_processing import saved_trips
from geo.trip_reports import DAY_PAGE_SIZE, saved_trip_day


def _adjacent_day_url(case, params, day, step):
    try:
        adjacent = day + timedelta(days=step)
        trip_day_intervals(adjacent)
    except OverflowError:
        return ""
    return reverse(
        "geo:case_map", args=(case.pk,), query=params | {"day": adjacent.isoformat()}
    )


def trip_day(request, case):
    form = TripMapForm(request.GET, case=case, day_view=True)
    valid = form.is_valid()
    vehicle_id = form.cleaned_data.get("vehicle_id") or None
    filters = {"vehicle_id": vehicle_id} if vehicle_id else {}
    day_params = {"mode": "day"} | filters
    if valid and "day" not in request.GET:
        latest = (
            saved_trips(case, vehicle_id=vehicle_id)
            .order_by("-end_at", "pk")
            .values_list("end_at", flat=True)
            .first()
        )
        day = timezone.localdate(latest)
        return redirect(
            reverse(
                "geo:case_map",
                args=(case.pk,),
                query=day_params | {"day": day.isoformat()},
            )
        )

    day = form.cleaned_data.get("day")
    if day:
        filters["day"] = day.isoformat()
        day_params["day"] = day.isoformat()
    context = {
        **case_context(case, request.user),
        **map_tile_context(request, case),
        "form": form,
        "day": day,
        "timezone_name": timezone.get_current_timezone_name(),
        "day_params": day_params,
        "map_url": reverse("geo:case_map", args=(case.pk,)),
        "history_url": reverse("geo:case_map", args=(case.pk,), query=filters),
        "trips": [],
    }
    if valid:
        page, partial_coverage = saved_trip_day(
            case,
            vehicle_id=vehicle_id,
            day_intervals=form.day_intervals,
            page=map_query(request.GET).get("page"),
        )
        page_params = day_params | {"page": page.number}
        origin = reverse("geo:case_map", args=(case.pk,), query=page_params)
        for number, trip in enumerate(page.object_list, page.start_index()):
            add_endpoint_returns(
                trip, f"{origin}#trip-{trip['id']}", case.pk, "Back to trips"
            )
            detail = reverse(
                "geo:trip_detail",
                args=(case.pk, trip["id"]),
                query=page_params | {"preview": trip["id"]},
            )
            trip.update(
                day_number=number,
                day_color=(number - 1) % DAY_PAGE_SIZE,
                detail_url=detail,
            )
        context.update(
            page_obj=page,
            partial_coverage=partial_coverage,
            trips=page.object_list,
            previous_day_url=_adjacent_day_url(case, day_params, day, -1),
            next_day_url=_adjacent_day_url(case, day_params, day, 1),
        )
    return render(request, "geo/trip_day.html", context)
