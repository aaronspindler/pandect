"""Assess trip addresses locally while retaining the original geocoder result."""

from collections import defaultdict
from datetime import timedelta
from unicodedata import normalize

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import (
    Case,
    Exists,
    F,
    Func,
    JSONField,
    OuterRef,
    Subquery,
    TextField,
    When,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast
from django.http import Http404
from django.utils import timezone

from cases.permissions import get_case_for_verified_user
from core.analysis.errors import AnalysisError
from core.analysis.execution import validate_execution
from core.evidence.queries import scoped_evidence
from core.models import AnalysisResult
from geo.address_register import (
    address_register_revision,
    civic_address,
    lookup_address,
    normalize_postal_code,
    parse_civic_address,
)
from geo.analysis.external.geocoding import Geocoder, GeocodingError
from geo.assessment_models import TripAddressAssessment, TripAddressAssessmentSource
from geo.coordinates import WEB_MERCATOR_MAX_LATITUDE, coordinate, distance_m
from geo.models import active_mitrail_gps_links
from geo.trip_models import VehicleTripSource
from geo.trip_processing import _current_generation_states, _trips

METHOD_VERSION = "trip-address.3"
RETRY_DEADLINE = timedelta(minutes=2)
REGISTER_AGREEMENT_M = 50
PRECISE_ADDRESS_TYPES = {"house", "building", "address", "apartments", "detached"}
Outcome = TripAddressAssessment.Outcome
Reason = TripAddressAssessment.Reason


def assessment_configuration():
    return f"{METHOD_VERSION}:{address_register_revision()}"


def _case_observations(case):
    return (
        scoped_evidence(case, "vehicle-location")
        .filter(is_archived=False, latitude__isnull=True)
        .exclude(import_batch__document__is_archived=True)
    )


def _active_observations(case):
    trips = _trips(case, _current_generation_states(case), "trip").order_by()
    current_trip = VehicleTripSource.objects.filter(
        case=case,
        input__case=case,
        input__observation_id=OuterRef("pk"),
        input__sha256=OuterRef("sha256"),
        input__generation_id=F("trip__generation_id"),
        input__ordinal=F("ordinal"),
        input__snapshot__is_archived=False,
        trip__in=trips,
        trip__vehicle_id=OuterRef("vehicle_id"),
    )
    gps_link = active_mitrail_gps_links(case).filter(observation_id=OuterRef("pk"))
    return _case_observations(case).filter(Exists(current_trip), ~Exists(gps_link))


def _assessment_sources(case):
    return TripAddressAssessmentSource.objects.filter(
        case=case,
        assessment__case=case,
        assessment__lookup__case=case,
        assessment__lookup__run__case=case,
        sha256=F("observation__sha256"),
    )


def active_assessment_sources(case):
    """Retained links expose only same-case, current, active observations."""
    return _assessment_sources(case).filter(observation__in=_case_observations(case))


def _latest_lookup_ids(case):
    """Select the latest private lookup once per exact vehicle input."""
    from geo.map_geocoding import local_forward_runs

    runs = local_forward_runs(case).order_by().values("id", "created_at", "inputs")
    sql, params = runs.query.sql_with_params()
    return RawSQL(
        f"""
        SELECT jsonb_object_agg(latest.source_key::text, latest.id)
        FROM (
            SELECT DISTINCT ON (source_key)
                jsonb_build_array(
                    source.value -> 'evidence_id', source.value -> 'sha256'
                ) AS source_key,
                run.id
            FROM ({sql}) AS run
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(run.inputs) = 'array' THEN run.inputs
                     ELSE '[]'::jsonb END
            ) AS source(value)
            WHERE source.value -> 'kind' = '"vehicle-location"'::jsonb
            ORDER BY source_key, run.created_at DESC, run.id
        ) AS latest
        """,
        params,
        output_field=JSONField(),
    )


def _current_sources(case, *, case_wide=False):
    from geo.map_geocoding import latest_local_run

    assessments = TripAddressAssessment.objects.filter(
        case=case,
        lookup_id=OuterRef("assessment__lookup_id"),
        finding_index=OuterRef("assessment__finding_index"),
    )
    order = ["-created_at", "-pk"]
    if register_revision := address_register_revision():
        order.insert(
            0,
            Case(
                When(
                    register_revision=register_revision,
                    method_version=METHOD_VERSION,
                    then=0,
                ),
                default=1,
            ),
        )
    applicable = assessments.order_by(*order).values("pk")[:1]
    sources = (
        _assessment_sources(case)
        .filter(observation__in=_active_observations(case))
        .filter(assessment_id=Subquery(applicable))
    )
    if case_wide:
        # An uncorrelated scalar subquery builds the lookup once. An IN join
        # can rescan the expanded run inputs for every source link.
        source_key = Cast(
            Func("observation_id", "sha256", function="jsonb_build_array"), TextField()
        )
        return sources.alias(
            current_lookup=Func(
                _latest_lookup_ids(case),
                source_key,
                function="jsonb_extract_path_text",
                output_field=TextField(),
            ),
            lookup_run=Cast("assessment__lookup__run_id", TextField()),
        ).filter(lookup_run=F("current_lookup"))
    return sources.alias(
        current_lookup=latest_local_run(
            case, "vehicle-location", id_field="observation_id"
        )
    ).filter(assessment__lookup__run_id=F("current_lookup"))


def current_address_assessments(case, *, assessment_id=None):
    current_sources = _current_sources(case, case_wide=assessment_id is None)
    assessments = TripAddressAssessment.objects.filter(
        case=case,
        lookup__case=case,
        lookup__run__case=case,
    ).filter(Exists(current_sources.filter(assessment_id=OuterRef("pk"))))
    if assessment_id is not None:
        assessments = assessments.filter(pk=assessment_id)
    return assessments


def assessments_for_observations(case, observations, *, include_details=False):
    checksums = dict(observations)
    links = (
        _current_sources(case)
        .filter(observation_id__in=checksums)
        .select_related("assessment")
    )
    if not include_details:
        links = links.defer("assessment__details")
    return {
        link.observation_id: link.assessment
        for link in links
        if checksums[link.observation_id] == link.sha256
    }


def add_candidate_address_checks(case, result, items, source_map):
    """Attach current conflicts to their exact visible geocoder candidates."""
    candidates = [item for item in items if item["can_select_estimate"]]
    sources = {
        source_id: source.item
        for item in candidates
        for source_id in item.get("source_ids", [])
        if (source := source_map.get(source_id))
        and source.kind == "vehicle-location"
        and source.derived_result_id is None
    }
    if not sources:
        return
    assessments = assessments_for_observations(
        case,
        {(source.pk, source.sha256) for source in sources.values()},
        include_details=True,
    )
    for item in candidates:
        matches = {}
        for source_id in item.get("source_ids", []):
            source = sources.get(source_id)
            assessment = assessments.get(source.pk) if source else None
            if (
                assessment
                and assessment.lookup_id == result.pk
                and assessment.outcome in {Outcome.FLAGGED, Outcome.UNMAPPED}
                and assessment.details.get(
                    "candidate_finding_index", assessment.finding_index
                )
                == item["index"]
            ):
                matches[assessment.pk] = assessment
        item["trip_address_checks"] = list(matches.values())


def assessment_revision(case):
    return (
        TripAddressAssessment.objects.filter(case=case)
        .order_by("-updated_at", "-pk")
        .values_list("updated_at", flat=True)
        .first()
    )


def _local_forward(run):
    execution = run.parameters.get("_execution") or {}
    return (
        run.operation == "geocode_locations"
        and run.method_version == "2"
        and not run.external_processing
        and run.parameters.get("reverse") is not True
        and execution.get("backend") == "local"
        and execution.get("location") == "local"
        and execution.get("purpose") == "geocode"
        and execution.get("url")
        and execution.get("version")
    )


def queue_lookup_assessment(result, actor_id):
    """Enqueue alongside publication, after a private forward lookup is retained."""
    if _local_forward(result.run) and any(
        source.get("kind") == "vehicle-location" for source in result.run.inputs
    ):
        from geo.tasks import assess_trip_address_lookup

        assess_trip_address_lookup.enqueue(str(result.pk), str(actor_id))


def queue_saved_assessments(case, actor, rows):
    """Reuse exact retained results in the existing bounded trip preparation pass."""
    from geo.map_geocoding import latest_local_run

    address_rows = {str(row["id"]): row for row in rows if row["latitude"] is None}
    run_members = defaultdict(list)
    current_lookups = (
        _active_observations(case)
        .filter(pk__in=address_rows)
        .annotate(lookup_run=latest_local_run(case, "vehicle-location"))
        .values_list("pk", "lookup_run")
    )
    for observation_id, run_id in current_lookups:
        if run_id:
            run_members[run_id].append(address_rows[str(observation_id)])
    results = AnalysisResult.objects.filter(
        case=case, run__case=case, run_id__in=run_members
    )
    for result in results.select_related("run"):
        _refresh_legacy_addresses(result, run_members[result.run_id])
        queue_lookup_assessment(result, actor.pk)


def _refresh_legacy_addresses(result, rows):
    """Old display labels without usable civic fields get one original lookup."""
    candidates = defaultdict(list)
    for item in result.data.get("items", []):
        if item["label"].startswith("Geocode candidate "):
            for source_id in item["source_ids"]:
                candidates[source_id].append(item["values"])
    selectors = {
        (source["evidence_id"], source["sha256"]): source["id"]
        for source in result.run.inputs
        if source.get("kind") == "vehicle-location"
    }
    for row in rows:
        values = candidates.get(selectors.get((str(row["id"]), row["sha256"])))
        if not values or any("address_components" in value for value in values):
            continue
        raw = row["address"]
        address = parse_civic_address(raw)
        if (
            address
            and len(_matching_candidates(raw, address, values)) != 1
            and _register_point(lookup_address(address)) is None
        ):
            row.setdefault("geocode", {})["new"] = True


def _candidate_address(candidate):
    facts = candidate.get("address_components")
    if isinstance(facts, dict):
        if facts.get("country_code", "").lower() != "ca":
            return None
        province = facts.get("state") or facts.get("ISO3166-2-lvl4", "").removeprefix(
            "CA-"
        )
        return civic_address(
            number=facts.get("house_number", ""),
            street=facts.get("road") or facts.get("pedestrian", ""),
            municipality=next(
                (
                    facts[key]
                    for key in ("city", "town", "village", "municipality")
                    if facts.get(key)
                ),
                "",
            ),
            province=province,
            unit=facts.get("unit", ""),
            postal_code=normalize_postal_code(facts.get("postcode", "")),
        )
    text = candidate.get("address", "")
    if not isinstance(text, str):
        return None
    # Historical formatted results can demonstrate a simple exact match. Leave
    # other formats for explicit review rather than inferring street components.
    return parse_civic_address(text)


def _exact_foreign_address(raw, candidate):
    facts = candidate.get("address_components") or {}
    country = facts.get("country_code", "").lower()
    if (
        len(country) != 2
        or not country.isascii()
        or not country.isalpha()
        or country == "ca"
    ):
        return False

    def text(value):
        return " ".join(normalize("NFKC", value).casefold().split())

    house = text(facts.get("house_number", ""))
    road = text(facts.get("road", ""))
    label = candidate.get("address", "")
    if not house or not road or not isinstance(label, str):
        return False
    expected = [text(part) for part in raw.split(",")]
    returned = [text(part) for part in label.split(",")]
    if returned[:2] == [house, road]:
        returned[:2] = [f"{house} {road}"]
    return (
        len(expected) >= 3 and expected[0] == f"{house} {road}" and expected == returned
    )


def _matching_candidates(raw, address, candidates):
    plausible = []
    for candidate in candidates:
        returned = _candidate_address(candidate)
        matches = (
            returned is not None and returned.key == address.key
            if address is not None
            else _exact_foreign_address(raw, candidate)
        )
        if not matches:
            continue
        try:
            position = coordinate(candidate.get("latitude"), candidate.get("longitude"))
        except ValueError:
            continue
        if abs(position[0]) <= WEB_MERCATOR_MAX_LATITUDE:
            plausible.append((candidate, returned, list(position)))
    return plausible


def _precise_candidate(candidate):
    return (
        candidate.get("granularity") in PRECISE_ADDRESS_TYPES
        or candidate.get("object_type") in PRECISE_ADDRESS_TYPES
    )


def _plausible_candidate(address, plausible):
    if len(plausible) != 1:
        reason = (
            Reason.ADDRESS_UNSUPPORTED if address is None else Reason.ADDRESS_DISAGREES
        )
        if plausible:
            reason = Reason.LOCATION_AMBIGUOUS
        return reason, None, None
    candidate, returned, position = plausible[0]
    return (
        Reason.CLEAR if _precise_candidate(candidate) else Reason.LOCATION_UNCERTAIN,
        (candidate, returned),
        position,
    )


def _record_register(details, reference, *, province):
    if reference.release or reference.status in {"ambiguous", "no_match", "matched"}:
        details.update(
            register_release=reference.release,
            register_province=province,
            register_reference=reference.reference,
            register_postal_code=reference.postal_code,
            register_attribution=reference.attribution,
        )
    return {
        "ambiguous": Reason.REGISTER_AMBIGUOUS,
        "no_match": Reason.REGISTER_NO_MATCH,
        "matched": Reason.POSTAL_CHECKED,
    }.get(reference.status, Reason.REGISTER_UNAVAILABLE)


def _register_point(reference):
    if not reference.location_reference:
        return None
    try:
        point = coordinate(reference.latitude, reference.longitude)
    except ValueError:
        return None
    return list(point) if abs(point[0]) <= WEB_MERCATOR_MAX_LATITUDE else None


def _record_candidate(details, prefix, candidate, returned):
    details.update(
        {
            f"{prefix}_address": candidate.get("address", ""),
            f"{prefix}_postal_code": returned.postal_code if returned else "",
            f"{prefix}_reference": candidate.get("reference_id", ""),
        }
    )
    if "finding_index" in candidate:
        details["candidate_finding_index"] = candidate["finding_index"]


def _assess_register_point(address, reference, point, matches, details):
    details.update(
        register_position=point,
        register_location_reference=reference.location_reference,
    )
    distances = [
        (distance_m(point, position), candidate, returned)
        for candidate, returned, position in matches
    ]
    precise = [entry for entry in distances if _precise_candidate(entry[1])]
    nearby = [entry for entry in precise if entry[0] <= REGISTER_AGREEMENT_M]
    postal_conflict = (
        address.postal_code
        and reference.postal_code
        and address.postal_code != reference.postal_code
    )
    corroborating = (
        [entry for entry in nearby if entry[2].postal_code == reference.postal_code]
        if postal_conflict
        else []
    )
    conflicting = (
        [
            entry
            for entry in (nearby if precise else distances)
            if entry[2].postal_code and entry[2].postal_code != address.postal_code
        ]
        if address.postal_code and not reference.postal_code
        else []
    )
    if distances:
        distance, candidate, returned = min(
            corroborating or conflicting or precise or distances,
            key=lambda entry: entry[0],
        )
        _record_candidate(details, "candidate", candidate, returned)
        details["register_distance_m"] = round(distance, 1)

    if precise and not nearby:
        outcome, reason = Outcome.FLAGGED, Reason.REGISTER_POSITION_CONFLICT
    elif postal_conflict and not corroborating:
        outcome, reason = Outcome.FLAGGED, Reason.POSTAL_DISAGREES
    elif conflicting:
        outcome, reason = Outcome.FLAGGED, Reason.REGISTER_POSTAL_UNRESOLVED
    else:
        outcome, reason = Outcome.CLEAR, Reason.REGISTER_POSITION
    return outcome, reason, point, reference.attribution, details


def _uses_register(reason, details):
    return "register_release" in details or reason == Reason.REGISTER_UNAVAILABLE


def _assess(
    raw, candidates, *, register_version="", no_match=False, failure="", retry=False
):
    address = parse_civic_address(raw)
    prefix = "retry" if retry else "candidate"
    details = {
        "original_address": raw,
        "original_postal_code": address.postal_code if address else "",
    }
    if failure:
        details["failure_code"] = failure
    matches = _matching_candidates(raw, address, candidates)
    reason, plausible, position = _plausible_candidate(address, matches)
    if plausible is not None:
        _record_candidate(details, prefix, *plausible)
    elif candidates:
        details[f"{prefix}_address"] = candidates[0].get("address", "")

    postal_conflict = bool(
        address and plausible and plausible[1].postal_code != address.postal_code
    )
    reference = None
    postal_reason = Reason.REGISTER_UNAVAILABLE
    if (
        address
        and not retry
        and (failure or no_match or reason != Reason.CLEAR or postal_conflict)
    ):
        reference = lookup_address(address)
        if reference.revision == register_version:
            postal_reason = _record_register(
                details, reference, province=address.province
            )
            if point := _register_point(reference):
                return _assess_register_point(
                    address, reference, point, matches, details
                )

    if failure:
        return Outcome.FAILED, Reason.LOOKUP_FAILED, None, "", details
    if no_match:
        if address is None:
            return Outcome.UNMAPPED, Reason.ADDRESS_UNSUPPORTED, None, "", details
        if retry:
            return Outcome.UNMAPPED, Reason.RETRY_NO_MATCH, None, "", details
        if reference and postal_reason == Reason.POSTAL_CHECKED and reference.query:
            details["retry_query"] = reference.query
            return Outcome.QUEUED, Reason.RETRY_PENDING, None, "", details
        return Outcome.UNMAPPED, postal_reason, None, "", details
    if plausible is None:
        return Outcome.UNMAPPED, reason, None, "", details
    candidate, returned = plausible
    attribution = " · ".join(
        dict.fromkeys(
            candidate[key] for key in ("Attribution", "licence") if candidate.get(key)
        )
    )[:4000]
    if postal_conflict:
        if retry:
            return (
                Outcome.FLAGGED,
                Reason.POSTAL_DISAGREES,
                position,
                attribution,
                details,
            )
        if (
            postal_reason == Reason.POSTAL_CHECKED
            and details["register_postal_code"] != returned.postal_code
        ):
            postal_reason = Reason.POSTAL_DISAGREES
        if reason == Reason.CLEAR or postal_reason != Reason.POSTAL_CHECKED:
            reason = postal_reason
    outcome = (
        Outcome.CLEAR
        if reason in (Reason.CLEAR, Reason.POSTAL_CHECKED)
        else Outcome.FLAGGED
    )
    return outcome, reason, position, attribution, details


def _authorized_lookup(lookup):
    run = lookup.run
    if not _local_forward(run) or run.status not in {"complete", "partial"}:
        raise Http404("Trip address lookup is unavailable.")


def _lookup_observations(case, lookup, observation_ids):
    from geo.map_geocoding import latest_local_run

    return (
        _active_observations(case)
        .filter(pk__in=observation_ids)
        .alias(current_lookup=latest_local_run(case, "vehicle-location"))
        .filter(current_lookup=lookup.run_id)
        .order_by()
    )


def _write_assessment(case, lookup, index, register_version, originals, values):
    from geo.tasks import expire_trip_address_retry

    outcome, reason, position, attribution, details = values
    if not _uses_register(reason, details):
        register_version = ""
    if outcome == Outcome.QUEUED:
        previous = TripAddressAssessment.objects.filter(
            case=case,
            lookup=lookup,
            finding_index=index,
            retry_attempted_at__isnull=False,
        ).exclude(method_version=METHOD_VERSION, register_revision=register_version)
        if prior := previous.filter(
            details__retry_query=details["retry_query"]
        ).first():
            # A register replacement can retain the same corrected address.
            # Reuse the prior response without awarding another request.
            if prior.outcome == Outcome.QUEUED:
                return None
            outcome, reason = prior.outcome, prior.reason
            position, attribution = prior.position, prior.attribution
            details.update(
                {
                    key: value
                    for key, value in prior.details.items()
                    if key.startswith("retry_") or key == "failure_code"
                }
            )
            details["retry_reused_from"] = str(prior.pk)
        elif previous.exists():
            outcome = Outcome.UNMAPPED
            reason = Reason.RETRY_ALREADY_USED
            details.pop("retry_query", None)
    # The result/index and reference revision define the same assessment on
    # duplicate deliveries, even when different editors start saved-trip work.
    now = timezone.now()
    assessment, created = TripAddressAssessment.objects.get_or_create(
        case=case,
        lookup=lookup,
        finding_index=index,
        method_version=METHOD_VERSION,
        register_revision=register_version,
        defaults={
            "outcome": outcome,
            "reason": reason,
            "position": position,
            "attribution": attribution,
            "details": details,
            "retry_attempted_at": now if outcome == Outcome.QUEUED else None,
        },
    )
    TripAddressAssessmentSource.objects.bulk_create(
        [
            TripAddressAssessmentSource(
                assessment=assessment,
                case=case,
                observation_id=observation_id,
                sha256=sha256,
            )
            for observation_id, sha256 in originals
        ],
        ignore_conflicts=True,
    )
    if created and outcome == Outcome.QUEUED:
        # This reservation and watchdog commit before the single network call.
        expire_trip_address_retry.using(run_after=now + RETRY_DEADLINE).enqueue(
            str(assessment.pk)
        )
        return assessment
    return None


def _retry(assessment, actor_id):
    lookup = assessment.lookup
    query = assessment.details["retry_query"]
    result_details = dict(assessment.details)
    candidates = []
    try:
        case = get_case_for_verified_user(actor_id, lookup.case_id, edit=True)
        validate_execution(lookup.run, case)
        if assessment.register_revision != address_register_revision():
            raise Http404
        fresh_reservation = _current_sources(case).filter(
            assessment=assessment,
            assessment__outcome=Outcome.QUEUED,
            assessment__retry_attempted_at__gt=timezone.now() - RETRY_DEADLINE,
        )
        if not fresh_reservation.exists():
            expire_retry(assessment.pk)
            raise Http404
        client = Geocoder()
        result_details.update(
            retry_provider=client.name,
            retry_provider_version=client.version,
            retry_time=timezone.now().isoformat(),
        )
        candidates = client.lookup(address=query)
        outcome, reason, position, attribution, returned = _assess(
            query, candidates, no_match=not candidates, retry=True
        )
        result_details.update(
            {key: value for key, value in returned.items() if key.startswith("retry_")}
        )
    except GeocodingError as exc:
        outcome, reason, position, attribution = (
            Outcome.FAILED,
            Reason.LOOKUP_FAILED,
            None,
            "",
        )
        result_details["failure_code"] = exc.code
    except Http404, PermissionDenied, AnalysisError:
        expire_retry(assessment.pk, reason=Reason.ACCESS_CHANGED)
        return
    try:
        with transaction.atomic():
            case = get_case_for_verified_user(
                actor_id, lookup.case_id, edit=True, lock=True
            )
            validate_execution(lookup.run, case)
            if assessment.register_revision != address_register_revision():
                raise Http404
            if not _current_sources(case).filter(assessment=assessment).exists():
                raise Http404
            TripAddressAssessment.objects.filter(
                case=case, pk=assessment.pk, outcome=Outcome.QUEUED
            ).update(
                outcome=outcome,
                reason=reason,
                position=position,
                attribution=attribution,
                details=result_details | {"retry_candidate_count": len(candidates)},
                updated_at=timezone.now(),
            )
    except Http404, PermissionDenied, AnalysisError:
        expire_retry(assessment.pk, reason=Reason.ACCESS_CHANGED)


def expire_retry(assessment_id, *, reason=Reason.RETRY_INTERRUPTED):
    pending = TripAddressAssessment.objects.filter(
        pk=assessment_id, outcome=Outcome.QUEUED
    )
    if reason == Reason.RETRY_INTERRUPTED:
        pending = pending.filter(
            retry_attempted_at__lte=timezone.now() - RETRY_DEADLINE
        )
    pending.update(outcome=Outcome.FAILED, reason=reason, updated_at=timezone.now())


def assess_lookup(lookup_id, actor_id):
    lookup = (
        AnalysisResult.objects.select_related("run")
        .filter(pk=lookup_id, case_id=F("run__case_id"))
        .first()
    )
    if lookup is None:
        return "unavailable"
    try:
        case = get_case_for_verified_user(actor_id, lookup.case_id, edit=True)
        _authorized_lookup(lookup)
        groups = defaultdict(list)
        for index, item in enumerate(lookup.data.get("items", [])):
            selectors = tuple(sorted(item.get("source_ids", [])))
            if selectors and item.get("values", {}).get("Lookup direction") == "search":
                groups[selectors].append((index, item))
        selected = {selector for selectors in groups for selector in selectors}
        inputs = [
            source
            for source in lookup.run.inputs
            if source["id"] in selected and source.get("kind") == "vehicle-location"
        ]
        # Read the addresses together and recheck eligibility before storing each group.
        observations = {
            str(pk): (sha256, address)
            for pk, sha256, address in _lookup_observations(
                case, lookup, {source["evidence_id"] for source in inputs}
            ).values_list("pk", "sha256", "address")
        }
        register_version = address_register_revision()
        for selectors, items in groups.items():
            index, first = items[0]
            checksums = {
                source["evidence_id"]: source["sha256"]
                for source in inputs
                if source["id"] in selectors
            }
            addresses = {
                saved[1]
                for observation_id, sha256 in checksums.items()
                if (saved := observations.get(observation_id)) and saved[0] == sha256
            }
            if len(addresses) != 1:
                continue
            candidates = [
                item["values"] | {"finding_index": finding_index}
                for finding_index, item in items
                if item["label"].startswith("Geocode candidate ")
            ]
            values = _assess(
                addresses.pop(),
                candidates,
                register_version=register_version,
                no_match=first["label"] == "No geocode match",
                failure=first["values"].get("Failure code", ""),
            )
            values[-1]["original_query"] = first["values"].get("Lookup query", "")
            with transaction.atomic():
                case = get_case_for_verified_user(
                    actor_id, lookup.case_id, edit=True, lock=True
                )
                _authorized_lookup(lookup)
                if _uses_register(values[1], values[-1]) and (
                    address_register_revision() != register_version
                ):
                    continue
                originals = [
                    (pk, sha256)
                    for pk, sha256 in _lookup_observations(
                        case, lookup, checksums
                    ).values_list("pk", "sha256")
                    if checksums[str(pk)] == sha256
                ]
                if not originals:
                    continue
                retry_attempt = _write_assessment(
                    case, lookup, index, register_version, originals, values
                )
            if retry_attempt is not None:
                _retry(retry_attempt, actor_id)
    except Http404, PermissionDenied, AnalysisError:
        return "unavailable"
    return "complete"
