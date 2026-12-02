"""Link retained miTrail GPS points to existing imported vehicle observations."""

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from itertools import batched
from pathlib import Path
from tempfile import TemporaryFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import connection

from cases.permissions import get_case_for_verified_user
from core.evidence.queries import scoped_evidence
from core.storage import (
    retain_uploaded_originals,
    staged_file_upload,
    verify_file_contents,
)
from document.models import DocumentEvidence
from geo.models import VehicleLocationGpsLink
from geo.vehicle_imports import MAX_BYTES, MAX_GROUPS, MAX_ROWS, iter_mitrail_history

SOURCE = "miTrail Asset Location - Detailed History"
CHUNK_SIZE = 500
MAX_FILES = 32
MAX_OFFSET_MINUTES = 24 * 60
COORDINATE_UNIT = Decimal("0.000001")
TELEMETRY_FIELDS = ("Address", "Speed", "Heading", "Trigger")


@dataclass(frozen=True, slots=True)
class SourcePoint:
    checksum: str
    row_number: int
    latitude: Decimal
    longitude: Decimal
    telemetry: tuple[str, ...]

    @property
    def coordinates(self):
        return self.latitude, self.longitude


def _telemetry(raw):
    if isinstance(raw, dict):
        cells = tuple(raw.get(field) for field in TELEMETRY_FIELDS)
        if all(isinstance(cell, str) for cell in cells):
            return tuple(" ".join(cell.casefold().split()) for cell in cells)
    return None


def _stage_csv(path, stack, remaining):
    """Use the same bounded private snapshot for parsing and original retention."""
    path = Path(path)
    if not path.is_file():
        raise ValidationError("Each Detailed History source must be a local file.")
    snapshot = stack.enter_context(TemporaryFile())
    size = 0
    with path.open("rb") as original:
        while chunk := original.read(min(64 * 1024, remaining - size + 1)):
            size += len(chunk)
            if size > remaining:
                raise ValidationError("The CSV files exceed the import size limit.")
            snapshot.write(chunk)
    if not size:
        raise ValidationError("A Detailed History source is empty.")
    snapshot.seek(0)
    upload = UploadedFile(snapshot, name=path.name, content_type="text/csv", size=size)
    checksum, size = stack.enter_context(staged_file_upload(upload, limit=MAX_BYTES))
    return upload, checksum, size


def _read_points(paths, timezone_name, stack, counts):
    if not 1 <= len(paths) <= MAX_FILES:
        raise ValidationError(f"Supply between 1 and {MAX_FILES} CSV files.")
    remaining = min(MAX_BYTES, settings.PANDECT_MAX_FILE_BYTES)
    uploads = {}
    positions = {}
    conflicts = set()
    serials = set()
    for path in paths:
        upload, checksum, size = _stage_csv(path, stack, remaining)
        remaining -= size
        uploads.setdefault(checksum, upload)
        for row in iter_mitrail_history(
            upload, timezone_name, expected_sha256=checksum, expected_size=size
        ):
            counts["rows"] += 1
            if counts["rows"] > MAX_ROWS:
                raise ValidationError(f"Supply at most {MAX_ROWS:,} rows per command.")
            if row["errors"] or row["received_at"] is None:
                counts["invalid"] += 1
                continue
            latitude = row["latitude"].quantize(COORDINATE_UNIT)
            longitude = row["longitude"].quantize(COORDINATE_UNIT)
            if (latitude, longitude) != (row["latitude"], row["longitude"]):
                counts["invalid"] += 1
                continue
            serial = row["serial_number"]
            serials.add(serial)
            if len(serials) > MAX_GROUPS:
                raise ValidationError(f"Supply at most {MAX_GROUPS} device serials.")
            key = serial, row["observed_at"], row["received_at"]
            point = SourcePoint(
                checksum,
                row["row_number"],
                latitude,
                longitude,
                _telemetry(row["raw_cells"]),
            )
            if key in conflicts:
                counts["conflicting"] += 1
            elif key not in positions:
                positions[key] = point
            elif (
                positions[key].coordinates == point.coordinates
                and positions[key].telemetry == point.telemetry
            ):
                counts["duplicate_rows"] += 1
            else:
                del positions[key]
                conflicts.add(key)
                counts["conflicting"] += 2
    return uploads, positions


def _match_observations(case, positions, counts):
    observations = scoped_evidence(case, "vehicle-location").filter(
        is_archived=False,
        source_row__gte=2,
        latitude__isnull=True,
        longitude__isnull=True,
        import_batch__status="complete",
        import_batch__completed_at__isnull=False,
        import_batch__document__is_archived=False,
    )
    offset = timedelta(minutes=counts["observation_time_offset_minutes"])
    shifted = {}
    for key in positions:
        serial, created_at, received_at = key
        try:
            shifted[(serial, created_at + offset, received_at + offset)] = key
        except OverflowError:
            counts["invalid"] += 1
    times = {key[1] for key in shifted}
    if offset:
        times.update(key[1] for key in shifted.values())
    matches = {}
    alternatives = set()
    for created_times in batched(sorted(times), CHUNK_SIZE, strict=False):
        rows = (
            observations.filter(observed_at__in=created_times)
            .order_by()
            .values_list("pk", "sha256", "raw_row", "observed_at", "received_at")
        )
        for pk, checksum, raw, created_at, received_at in rows.iterator():
            serial = raw.get("Serial Number") if isinstance(raw, dict) else None
            if not isinstance(serial, str):
                continue
            key = serial.strip(), created_at, received_at
            if key in shifted:
                matches[key] = (
                    None if key in matches else (pk, checksum, _telemetry(raw))
                )
            if (
                offset
                and key in positions
                and positions[key].telemetry == _telemetry(raw)
            ):
                alternatives.add(key)
    matched = []
    for shifted_key, original_key in shifted.items():
        point = positions[original_key]
        if shifted_key not in matches:
            counts["unmatched"] += 1
        elif matches[shifted_key] is None:
            counts["ambiguous"] += 1
        else:
            pk, checksum, telemetry = matches[shifted_key]
            if telemetry != point.telemetry:
                counts["telemetry_mismatch"] += 1
            elif original_key in alternatives:
                counts["ambiguous"] += 1
            else:
                matched.append((pk, checksum, point))
    return matched


def _available_matches(case, timezone_name, matches, counts, *, links_ready):
    for batch in batched(matches, CHUNK_SIZE, strict=False):
        existing = {}
        if links_ready:
            existing = {
                link.observation_id: link
                for link in VehicleLocationGpsLink.objects.filter(
                    observation_id__in=[pk for pk, _, _ in batch]
                )
                .select_related("document")
                .only(
                    "case",
                    "observation",
                    "observation_sha256",
                    "latitude",
                    "longitude",
                    "timezone",
                    "observation_time_offset_minutes",
                    "document__case",
                    "document__is_archived",
                )
            }
        for pk, checksum, point in batch:
            if (link := existing.get(pk)) is None:
                yield pk, checksum, point
            elif (
                link.case_id == link.document.case_id == case.pk
                and not link.document.is_archived
                and link.observation_sha256 == checksum
                and link.timezone == timezone_name
                and link.observation_time_offset_minutes
                == counts["observation_time_offset_minutes"]
                and (link.latitude, link.longitude) == point.coordinates
            ):
                counts["already_linked"] += 1
            else:
                counts["conflicting"] += 1


def _document_sources(case, uploads, matches):
    checksums = {point.checksum for _, _, point in matches}
    sources = {}
    for document in DocumentEvidence.objects.filter(
        case=case, sha256__in=checksums
    ).order_by("is_archived", "created_at", "pk"):
        if document.byte_size == uploads[document.sha256].size:
            sources.setdefault(document.sha256, document)
    return sources


def _retain_documents(case, actor_id, uploads, matches, sources, originals, counts):
    documents = {}
    for checksum in dict.fromkeys(point.checksum for _, _, point in matches):
        document = sources.get(checksum)
        if document is None:
            upload = uploads[checksum]
            upload.seek(0)
            document = DocumentEvidence(
                case=case,
                uploaded_by_id=actor_id,
                title=SOURCE,
                source=SOURCE,
                file=upload,
            )
            document.full_clean()
            document.save()
            originals.append(document.file)
            counts["documents_retained"] += 1
        else:
            verify_file_contents(document, case.pk)
        documents[checksum] = document
    return documents


def _link(case, actor_id, timezone_name, uploads, positions, counts, *, originals=None):
    links_ready = (
        VehicleLocationGpsLink._meta.db_table in connection.introspection.table_names()
    )
    if originals is not None and not links_ready:
        raise ValidationError("Apply the miTrail GPS-link migration before linking.")
    matched = _match_observations(case, positions, counts)
    available = list(
        _available_matches(
            case, timezone_name, matched, counts, links_ready=links_ready
        )
    )
    sources = _document_sources(case, uploads, available)
    used_rows = set()
    if links_ready and sources:
        used_rows.update(
            VehicleLocationGpsLink.objects.filter(
                document__case=case, document__sha256__in=sources
            ).values_list("document__sha256", "source_row")
        )
    matches = []
    for match in available:
        point = match[2]
        document = sources.get(point.checksum)
        if document is not None and document.is_archived:
            counts["archived_source"] += 1
        elif (point.checksum, point.row_number) in used_rows:
            counts["conflicting"] += 1
        else:
            matches.append(match)
    counts["eligible"] = len(matches)
    if originals is None or not matches:
        return

    documents = _retain_documents(
        case, actor_id, uploads, matches, sources, originals, counts
    )
    for batch in batched(matches, CHUNK_SIZE, strict=False):
        VehicleLocationGpsLink.objects.bulk_create(
            [
                VehicleLocationGpsLink(
                    case=case,
                    observation_id=pk,
                    observation_sha256=checksum,
                    document=documents[point.checksum],
                    source_row=point.row_number,
                    timezone=timezone_name,
                    observation_time_offset_minutes=counts[
                        "observation_time_offset_minutes"
                    ],
                    latitude=point.latitude,
                    longitude=point.longitude,
                )
                for pk, checksum, point in batch
            ]
        )
    counts["linked"] = len(matches)


def link_history(
    actor_id,
    case_id,
    paths,
    timezone_name,
    *,
    apply=False,
    observation_time_offset_minutes=0,
):
    """Preview or atomically retain exact source links without adding observations."""
    case = get_case_for_verified_user(actor_id, case_id, edit=True)
    try:
        ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValidationError("Supply a valid IANA export timezone.") from error
    if (
        type(observation_time_offset_minutes) is not int
        or abs(observation_time_offset_minutes) > MAX_OFFSET_MINUTES
    ):
        raise ValidationError(
            "Supply an observation time offset within ±1,440 minutes."
        )

    counts = dict.fromkeys(
        (
            "rows",
            "invalid",
            "duplicate_rows",
            "unmatched",
            "ambiguous",
            "telemetry_mismatch",
            "conflicting",
            "already_linked",
            "archived_source",
            "eligible",
            "linked",
            "documents_retained",
        ),
        0,
    )
    counts["observation_time_offset_minutes"] = observation_time_offset_minutes
    with ExitStack() as stack:
        uploads, positions = _read_points(paths, timezone_name, stack, counts)
        if apply:
            with retain_uploaded_originals() as originals:
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '10s'")
                    cursor.execute("SET LOCAL statement_timeout = '60s'")
                case = get_case_for_verified_user(
                    actor_id, case_id, edit=True, lock=True
                )
                _link(
                    case,
                    actor_id,
                    timezone_name,
                    uploads,
                    positions,
                    counts,
                    originals=originals,
                )
        else:
            _link(case, actor_id, timezone_name, uploads, positions, counts)
    return counts
