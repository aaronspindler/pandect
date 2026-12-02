"""Bounded, read-time positions and provenance for saved vehicle trips."""

import hashlib
from collections import defaultdict

from django.db.models import OuterRef, Subquery
from django.http import Http404
from django.urls import reverse
from django.utils.dateparse import parse_datetime

from cases.models import CaseActivity
from core.analysis.navigation import finding_url
from core.evidence.queries import scoped_evidence
from core.models import (
    AnalysisFindingSource,
    AnalysisResult,
    AnalysisReview,
    AnalysisRun,
)
from geo.address_assessments import (
    assessment_configuration,
    assessment_revision,
    assessments_for_observations,
)
from geo.coordinates import (
    WEB_MERCATOR_MAX_LATITUDE,
    coordinate,
)
from geo.map_geocoding import (
    latest_local_run,
    local_forward_runs,
    local_geocoder_ready,
    supported_lookup_address,
)
from geo.models import active_mitrail_gps_links
from geo.trip_models import VehicleTrip

GEOMETRY_CHUNK_SIZE = 500
TRIP_SOURCE_PAGE_SIZE = 50


def geometry_revision(case, trip, *, reported_only=False):
    """Identify the current geometry after the caller verifies trip sources."""
    evidence = (
        CaseActivity.objects.filter(case=case)
        .values_list("evidence", flat=True)
        .first()
    )
    if evidence is None:
        raise Http404("Trip not found.")
    if reported_only:
        return hashlib.sha256(
            f"{trip.generation_id}\n{trip.pk}\n{evidence}".encode()
        ).hexdigest()

    # Reviews and new lookups can change an estimate during a replay.
    changes = {
        "latest_lookup": AnalysisRun.objects.filter(
            case=case, operation="geocode_locations"
        ),
        "latest_result": AnalysisResult.objects.filter(
            case=case, run__operation="geocode_locations"
        ),
        "latest_review": AnalysisReview.objects.filter(
            case=case, result__run__operation="geocode_locations"
        ),
    }
    revision = (
        VehicleTrip.objects.filter(pk=trip.pk, case=case)
        .annotate(
            **{
                name: Subquery(query.order_by("-created_at", "-pk").values("pk")[:1])
                for name, query in changes.items()
            }
        )
        .values_list("generation_id", "pk", *changes)
        .first()
    )
    if revision is None:
        raise Http404("Trip not found.")
    scope = "\n".join(
        map(
            str,
            (
                *revision,
                evidence,
                assessment_configuration(),
                assessment_revision(case),
            ),
        )
    )
    return hashlib.sha256(scope.encode()).hexdigest()


def _latest_reviewed_result(case):
    """Find review activity about this exact observation, including older runs."""
    reviewed_at = (
        AnalysisReview.objects.filter(
            case=case,
            result_id=OuterRef("finding__result_id"),
            item_index=OuterRef("finding__item_index"),
        )
        .order_by("-created_at", "id")
        .values("created_at")[:1]
    )
    return Subquery(
        AnalysisFindingSource.objects.filter(
            case=case,
            kind="vehicle-location",
            evidence_id=OuterRef("pk"),
            source_sha256=OuterRef("sha256"),
            finding__case=case,
            finding__result__case=case,
            finding__result__run__in=local_forward_runs(case).filter(
                status__in=("complete", "partial")
            ),
        )
        .annotate(reviewed_at=Subquery(reviewed_at))
        .filter(reviewed_at__isnull=False)
        .order_by("-reviewed_at", "id")
        .values("finding__result_id")[:1]
    )


def _apply_reported_position(row, latitude, longitude, *, label="Reported coordinates"):
    try:
        latitude, longitude = coordinate(latitude, longitude)
    except ValueError:
        row["position_label"] = "Reported coordinates are invalid"
    else:
        if abs(latitude) <= WEB_MERCATOR_MAX_LATITUDE:
            row.update(
                position=[latitude, longitude],
                position_kind="reported",
                position_label=label,
            )
        else:
            row["position_label"] = "Outside map display range"


def source_positions(case, inputs):
    """Resolve a bounded source slice with reported and reviewed positions first."""
    rows = []
    addresses = []
    for item in inputs:
        original = item.snapshot
        row = {
            "ordinal": item.ordinal,
            "id": str(item.observation_id),
            "title": original["title"],
            "place": original["address"]
            or f"{original['latitude']}, {original['longitude']}",
            "time": parse_datetime(original["observed_at"])
            if original.get("observed_at")
            else None,
            "speed_kmh": original.get("speed_kmh"),
            "url": reverse(
                "core:evidence:detail",
                args=(case.pk, "vehicle-location", item.observation_id),
            ),
            "row": original.get("source_row"),
            "import_url": reverse(
                "geo:vehicle_import_review", args=(case.pk, original["import_id"])
            )
            if original.get("import_id")
            else "",
            "position": None,
            "position_kind": "",
            "position_label": "Address awaiting local lookup",
            "position_reason": "",
            "estimate_url": "",
            "assessment_id": None,
            "attribution": "",
        }
        if original.get("latitude") is not None:
            _apply_reported_position(row, original["latitude"], original["longitude"])
        else:
            addresses.append((item, row))
        rows.append(row)
    if not addresses:
        return rows

    gps_links = {
        link.observation_id: link
        for link in active_mitrail_gps_links(case).filter(
            observation_id__in=[item.observation_id for item, _ in addresses]
        )
    }
    remaining = []
    for item, row in addresses:
        link = gps_links.get(item.observation_id)
        if link is None or link.observation_sha256 != item.sha256:
            remaining.append((item, row))
            continue
        _apply_reported_position(
            row, link.latitude, link.longitude, label="Reported miTrail GPS coordinates"
        )
        row.update(
            gps_source_url=reverse(
                "core:evidence:detail", args=(case.pk, "document", link.document_id)
            ),
            gps_source_row=link.source_row,
        )
    addresses = remaining
    if not addresses:
        return rows

    assessments = assessments_for_observations(
        case, [(item.observation_id, item.sha256) for item, _ in addresses]
    )
    lookups = {
        source_id: (sha256, lookup_id, reviewed_result)
        for source_id, sha256, lookup_id, reviewed_result in scoped_evidence(
            case, "vehicle-location"
        )
        .filter(
            pk__in=[item.observation_id for item, _ in addresses], is_archived=False
        )
        .annotate(
            lookup_id=latest_local_run(case, "vehicle-location"),
            reviewed_result=_latest_reviewed_result(case),
        )
        .values_list("pk", "sha256", "lookup_id", "reviewed_result")
    }
    by_result = defaultdict(list)
    by_run = defaultdict(list)
    local_ready = local_geocoder_ready()
    for item, row in addresses:
        sha256, run_id, reviewed_result = lookups.get(
            item.observation_id, (None, None, None)
        )
        if sha256 != item.sha256:
            row["position_label"] = "Source position unavailable"
            continue
        assessment = assessments.get(item.observation_id)
        if assessment:
            row["assessment_id"] = assessment.pk
        if reviewed_result:
            by_result[reviewed_result].append((item, row))
        elif assessment:
            _apply_assessment(assessment, row)
        elif run_id:
            by_run[run_id].append((item, row))
        elif not supported_lookup_address(item.snapshot["address"]):
            row["position_label"] = "Address is unsupported for lookup"
        elif not local_ready:
            row["position_label"] = "Local address lookup is not configured"

    _apply_reviewed_estimates(case, by_result)
    _apply_lookup_status(case, by_run, local_ready=local_ready)
    return rows


def _address_items(result, item):
    source_ids = {
        source["id"]
        for source in result.run.inputs
        if source.get("kind") == "vehicle-location"
        and source.get("evidence_id") == str(item.observation_id)
        and source.get("sha256") == item.sha256
    }
    return (
        (index, finding.get("values", {}))
        for index, finding in enumerate(result.data.get("items", []))
        if source_ids.intersection(finding.get("source_ids", []))
    )


def _apply_assessment(assessment, row):
    row["position_reason"] = assessment.get_reason_display()
    position = None
    if assessment.position is not None:
        try:
            latitude, longitude = coordinate(*assessment.position)
        except TypeError, ValueError:
            pass
        else:
            if abs(latitude) <= WEB_MERCATOR_MAX_LATITUDE:
                position = [latitude, longitude]
    if assessment.outcome == "clear" and position is not None:
        row.update(
            position=position,
            position_kind="estimate",
            position_label="Address estimate",
            attribution=assessment.attribution,
        )
    elif assessment.outcome in {"clear", "flagged", "unmapped"}:
        row.update(
            position=position,
            position_kind="flagged",
            position_label="Flagged address estimate"
            if position
            else "Address unresolved",
            attribution=assessment.attribution,
        )
    elif assessment.outcome == "failed":
        row["position_label"] = "Address check failed"
    else:
        row["position_label"] = "Address check in progress"


def _apply_reviewed_estimates(case, by_result):
    if not by_result:
        return
    reviews = defaultdict(dict)
    for result_id, index, decision in (
        AnalysisReview.objects.filter(
            case=case,
            result__case=case,
            result_id__in=by_result,
            item_index__isnull=False,
        )
        .order_by("result_id", "item_index", "-created_at", "id")
        .distinct("result_id", "item_index")
        .values_list("result_id", "item_index", "decision")
    ):
        reviews[result_id][index] = decision
    for result in (
        AnalysisResult.objects.filter(case=case, run__case=case, pk__in=by_result)
        .select_related("run")
        .iterator(chunk_size=1)
    ):
        decisions = reviews[result.pk]
        for item, row in by_result[result.pk]:
            accepted = []
            row["position_label"] = "Address estimate cleared"
            for index, values in _address_items(result, item):
                if index not in decisions:
                    continue
                row["estimate_url"] = finding_url(case.pk, result.run_id, index)
                if decisions[index] != AnalysisReview.Decision.ACCEPTED:
                    continue
                try:
                    position = coordinate(
                        values.get("latitude"), values.get("longitude")
                    )
                except ValueError:
                    continue
                accepted.append((index, position, values))
            if len(accepted) > 1:
                row["position_label"] = (
                    "Multiple estimates selected. Leave one selected."
                )
            elif accepted:
                index, position, values = accepted[0]
                row["estimate_url"] = finding_url(case.pk, result.run_id, index)
                if abs(position[0]) > WEB_MERCATOR_MAX_LATITUDE:
                    row["position_label"] = "Address estimate outside map display range"
                    continue
                row.update(
                    position=list(position),
                    position_kind="estimate",
                    position_label="Selected address estimate",
                    attribution=" · ".join(
                        dict.fromkeys(
                            str(values[key])
                            for key in ("Attribution", "licence")
                            if values.get(key)
                        )
                    ),
                )


def _apply_lookup_status(case, by_run, *, local_ready):
    if not by_run:
        return
    for run in (
        AnalysisRun.objects.filter(case=case, pk__in=by_run)
        .select_related("result")
        .iterator(chunk_size=1)
    ):
        result = getattr(run, "result", None)
        for item, row in by_run[run.pk]:
            row["estimate_url"] = reverse(
                "core:analysis:detail", args=(case.pk, run.pk)
            )
            if run.status in {"queued", "running"}:
                row["position_label"] = "Local address lookup in progress"
                continue
            if (
                run.status not in {"complete", "partial"}
                or not result
                or result.case_id != case.pk
            ):
                row["position_label"] = "Local address lookup needs attention"
                continue
            row["address_check_needed"] = local_ready
            row["position_label"] = "No usable local address match"
            for index, values in _address_items(result, item):
                if values.get("Failure code"):
                    row["position_label"] = "Local address lookup needs attention"
                elif values.get("latitude") is not None:
                    row["estimate_url"] = finding_url(case.pk, run.pk, index)
                    row["position_label"] = "Address estimate awaiting check"
                    break
