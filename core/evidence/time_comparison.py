"""One reproducible comparison of retained readings. No ordering from dates."""

from datetime import UTC, datetime
from hashlib import sha256
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError

from core.storage import canonical_bytes
from document.analysis.presentation import transaction_rows

MAX_ROWS = 6


def digest(value):
    return sha256(canonical_bytes(value)).hexdigest()


def elapsed_seconds(first, second):
    """Only instants with an explicit clock can participate, even over a fold."""
    if any(
        not isinstance(at, datetime) or at.utcoffset() is None for at in (first, second)
    ):
        return None
    return abs((second.astimezone(UTC) - first.astimezone(UTC)).total_seconds())


def readings(comparison, *, verified_rows=None):
    """Also runs before transfer publication, using only the supplied records."""
    try:
        return _readings(comparison, verified_rows)
    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OverflowError,
        ZoneInfoNotFoundError,
    ):
        raise ValidationError(
            "Check the selected records and clock readings."
        ) from None


def _readings(comparison, rows):
    case_id = comparison.case_id
    call, member, result = comparison.call, comparison.member, comparison.result
    run = result.run
    trip, source = member.trip, member.input
    generation, observation = trip.generation, source.observation
    zone = ZoneInfo(comparison.timezone)
    if (
        comparison.version != 1
        or not 0 <= comparison.window_minutes <= 1440
        or bool(comparison.phone_call_id) == bool(comparison.facetime_id)
        or any(
            record.case_id != case_id
            for record in (
                call,
                member,
                source,
                observation,
                trip,
                generation,
                result,
                run,
            )
        )
        or run.operation != "native_text"
        or run.status not in ("complete", "partial")
        or trip.kind != "trip"
        or trip.evidence_state != "active"
        or source.generation_id != trip.generation_id
        or source.ordinal != member.ordinal
        or trip.vehicle_id != generation.vehicle_id
        or observation.vehicle_id != trip.vehicle_id
        or source.sha256 != observation.sha256
        or any(
            sha256(item.original_bytes()).hexdigest() != item.sha256
            for item in (observation, call)
        )
        or not isinstance(comparison.rows, list)
        or not 1 <= len(comparison.rows) <= MAX_ROWS
        or any(not isinstance(key, str) or len(key) > 20 for key in comparison.rows)
        or len(set(comparison.rows)) != len(comparison.rows)
    ):
        raise ValueError
    if rows is None:
        rows = transaction_rows(result)
    selected = [entry for key, entry in rows.items() if key in comparison.rows]
    if len(selected) != len(comparison.rows):
        raise ValueError
    duration = elapsed_seconds(call.occurred_at, observation.observed_at)
    if duration is None:
        raise ValueError
    return {
        "version": comparison.version,
        "case_id": str(case_id),
        "timezone": comparison.timezone,
        "window_minutes": comparison.window_minutes,
        "call": {
            "kind": call.communication_kind,
            "id": str(call.pk),
            "sha256": call.sha256,
            "start": call.occurred_at.astimezone(zone).isoformat(),
            "export": call.original_data().get("source"),
            "duration_seconds": call.duration.total_seconds()
            if call.duration is not None
            else None,
        },
        "member": {
            "id": str(member.pk),
            "input_id": str(source.pk),
            "snapshot_sha256": digest(source.snapshot),
            "observation_id": str(observation.pk),
            "sha256": observation.sha256,
            "observed": observation.observed_at.astimezone(zone).isoformat(),
            "export": observation.original_data().get("import"),
            "trip_id": str(trip.pk),
            "generation_id": str(generation.pk),
            "method_version": generation.method_version,
            "revision": generation.revision,
            "ordinal": member.ordinal,
            "source_count": trip.source_count,
            "largest_gap_seconds": trip.largest_gap_seconds,
        },
        "extraction": {
            "run_id": str(run.pk),
            "result_id": str(result.pk),
            "method_version": run.method_version,
            "coverage": run.status,
            "precision": "calendar date",
            "within_day_order": "unknown",
        },
        "rows": selected,
        "elapsed_seconds": duration,
        "within_window": duration <= comparison.window_minutes * 60,
    }
