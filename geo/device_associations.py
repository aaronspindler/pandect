"""Compare confirmed Asset Location mappings without changing either import."""

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404
from django.utils.crypto import salted_hmac

from geo.models import DeviceAssociationReview
from geo.processing import case_imports
from geo.vehicle_imports import MAX_GROUPS, row_fingerprint
from people.choices import record_labels


def _completed(case):
    return case_imports(case).filter(
        status="complete", completed_at__isnull=False, requested_by__isnull=False
    )


def device_summary(case, batch, query):
    """Read only the saved lists of at most 100 pairs, never the full CSVs."""
    devices = batch.confirmed_devices()
    others = _completed(case).exclude(pk=batch.pk).order_by("-completed_at", "pk")
    comparisons = (
        Paginator(others.select_related("document"), 10).get_page(
            query.get("comparisons")
        )
        if devices
        else None
    )
    matches = []
    assignments = [
        (pair, batch.assigned_vehicle_id(index))
        for index, pair in enumerate(batch.groups[:MAX_GROUPS])
    ]
    vehicle_ids = {vehicle_id for _, vehicle_id in assignments if vehicle_id}
    for other in comparisons or ():
        for pair, (_, vehicle_id) in other.confirmed_devices().items():
            if pair in devices and devices[pair][1] != vehicle_id:
                index, current = devices[pair]
                vehicle_ids.add(vehicle_id)
                matches.append((other, index, pair, current, vehicle_id))
    labels = record_labels(case.vehicles.filter(pk__in=vehicle_ids).defer("notes"))
    disputes = [
        (other, index, pair, labels[str(current)], labels[str(vehicle)])
        for other, index, pair, current, vehicle in matches
        if str(current) in labels and str(vehicle) in labels
    ]
    comparison_query = query.copy()
    comparison_query.pop("disputes", None)
    return {
        "comparisons": comparisons,
        "comparison_query": comparison_query,
        "disputes": Paginator(disputes, 25).get_page(query.get("disputes")),
        "incomplete_devices": len(batch.groups) - len(devices),
        "assignments": [
            (pair, labels.get(str(vehicle_id))) for pair, vehicle_id in assignments
        ],
    }


def _assignment(case, batch, pair, vehicle, group, page):
    rows = batch.rows.filter(group_index=group).order_by("number")
    visible = Paginator(rows, 25).get_page(page)
    if not visible:
        raise Http404
    anchor = visible[0] if visible.number == 1 else rows.first()
    if not anchor or (anchor.asset, anchor.serial) != pair:
        raise Http404
    published = {
        item.source_row: item
        for item in batch.observations.filter(
            case=case, vehicle=vehicle, source_row__in=[row.number for row in visible]
        ).only("pk", "source_row", "is_archived", "raw_fingerprint")
    }
    for row in visible:
        if (
            row.errors
            or (row.asset, row.serial) != pair
            or row.fingerprint != row_fingerprint(row.raw)
        ):
            raise Http404
        row.skipped = row.duplicate and not batch.duplicates_confirmed
        item = published.get(row.number)
        if item and item.raw_fingerprint == row.fingerprint and not row.skipped:
            row.observation = item
    return {"batch": batch, "vehicle": vehicle, "anchor": anchor, "rows": visible}


def device_dispute(case, import_id, group, other_id, query, actor):
    batches = (
        _completed(case)
        .select_related("document", "requested_by")
        .in_bulk([import_id, other_id])
    )
    if len(batches) != 2 or group >= min(len(batches[import_id].groups), MAX_GROUPS):
        raise Http404
    batch, other = batches[import_id], batches[other_id]
    devices = batch.confirmed_devices()
    pair = next((pair for pair, value in devices.items() if value[0] == group), None)
    other_device = other.confirmed_devices().get(pair)
    if not other_device:
        raise Http404
    _, current = devices[pair]
    other_group, alternative = other_device
    vehicles = case.vehicles.defer("notes").in_bulk([current, alternative])
    if len(vehicles) != 2:
        raise Http404
    labels = record_labels(vehicles.values())
    assignments = []
    for source, vehicle_id, index, key in (
        (batch, current, group, "source_rows"),
        (other, alternative, other_group, "other_rows"),
    ):
        item = _assignment(
            case, source, pair, vehicles[vehicle_id], index, query.get(key)
        )
        assignments.append(item | {"label": labels[str(vehicle_id)], "page_key": key})

    first, second = sorted(
        (item["anchor"] for item in assignments), key=lambda row: row.pk
    )
    identity = {"case": case, "first_row": first, "second_row": second}
    review = DeviceAssociationReview(**identity, reviewed_by=actor)
    try:
        review.source_sha256 = review.source_digest()
    except ValidationError as error:
        raise Http404 from error
    history = DeviceAssociationReview.objects.filter(**identity).select_related(
        "reviewed_by__historical_attribution"
    )
    latest = history.first()
    versions = [
        (source.requested_by_id, source.document.archive_changed_at, vehicle.updated_at)
        for source, vehicle in (
            (batch, vehicles[current]),
            (other, vehicles[alternative]),
        )
    ]
    revision = salted_hmac(
        "geo.device_association",
        repr((actor.pk, review.source_sha256, versions, latest.pk if latest else None)),
    ).hexdigest()
    return {
        "assignments": assignments,
        "pair": pair,
        "review": review,
        "latest": latest,
        "changed": latest
        and (
            any(
                vehicle.updated_at > latest.reviewed_at for vehicle in vehicles.values()
            )
            or latest.source_sha256 != review.source_sha256
        ),
        "history": Paginator(history, 25).get_page(query.get("history")),
        "archived": batch.document.is_archived or other.document.is_archived,
        "revision": revision,
    }
