"""Interpret handset call histories and single-line carrier call details."""

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from core.csv_import import BoundedCSVRecords, CSVRecordLimitExceeded, utc_candidates
from core.storage import canonical_bytes

HEADERS = ("Call type", "Date", "Duration", "Number", "Contact", "Location", "Service")
CARRIER_HEADERS = (
    "Source number",
    "Calling number",
    "Called number",
    "Date",
    "Duration seconds",
    "Direction",
    "Tower",
    "Cell",
    "IMEI",
    "IMSI",
)
DEVICE_FIELDS = {"IMEI": re.compile(r"[0-9]{1,16}"), "IMSI": re.compile(r"[0-9]{1,15}")}
HANDSET_VERSION = "call-history-csv.v1"
PARSER_VERSION = "call-history-csv.v2"
MAX_ROWS = 20_000
MAX_BYTES = 16 * 1024 * 1024
MAX_FIELD_CHARS = 4096
MAX_RECORD_CHARS = 64 * 1024
UUID_PATTERN = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
SERVICE_PATTERN = re.compile(
    rf"(Phone|FaceTime Audio|FaceTime Video)(?:: {UUID_PATTERN})?"
)
TIMESTAMP_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")
DURATION_PATTERN = re.compile(r"([0-9]{2}):([0-5][0-9]):([0-5][0-9])")
NUMBER_PATTERN = re.compile(r"\+?[0-9(). -]{1,64}")
NUMBER_SEPARATORS = str.maketrans("", "", "(). -")


@dataclass
class ParsedCall:
    number: int
    raw: dict
    kind: str = ""
    direction: str = ""
    occurred_at: datetime | None = None
    duration: timedelta | None = None
    identifier: str = ""
    fingerprint: str = ""
    issue: str = ""


def import_file_limit():
    return min(MAX_BYTES, settings.PANDECT_MAX_FILE_BYTES)


def export_zone(name):
    try:
        return ZoneInfo(name)
    except TypeError, ValueError, ZoneInfoNotFoundError:
        raise ValidationError("Choose a valid export timezone.") from None


def _timestamp(raw, zone):
    try:
        if not TIMESTAMP_PATTERN.fullmatch(raw):
            raise ValueError
        local = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        candidates = utc_candidates(local, zone)
    except ValueError, OverflowError:
        raise ValueError(
            "Date must be a valid local timestamp such as 2025-02-10 15:30:00."
        ) from None
    if len(candidates) == 2:
        raise ValueError("This date occurs twice in the export timezone.")
    if not candidates:
        raise ValueError("This date does not exist in the export timezone.")
    return candidates.pop()


def _counterparty(raw):
    value = raw.strip()
    if NUMBER_PATTERN.fullmatch(value) and any(
        character.isdigit() for character in value
    ):
        return value
    if len(value) <= 254 and "@" in value:
        try:
            validate_email(value)
        except ValidationError:
            pass
        else:
            return value
    return ""


def phone_match_key(value):
    """Compare equivalent phone numbers while preserving reported values."""
    value = value.strip()
    if not NUMBER_PATTERN.fullmatch(value):
        return ""
    number = value.translate(NUMBER_SEPARATORS)
    if len(number) == 10 and not number.startswith("+"):
        return f"+1{number}"
    if len(number) == 11 and number.startswith("1"):
        return f"+{number}"
    return "" if number == "+" else number


def phone_matches(people):
    """Keep ambiguous case numbers separate from unknown numbers."""
    matches = {}
    for person in people:
        if key := phone_match_key(person.phone_number):
            matches[key] = None if key in matches else str(person.pk)
    return matches


def source_is_caller(row):
    """Use actual carrier parties even when the reported direction is unknown."""
    if "Source number" in row.raw:
        return phone_match_key(row.raw["Source number"]) == phone_match_key(
            row.raw["Calling number"]
        )
    return row.direction == "outgoing"


def _carrier_call(row, zone):
    raw = row.raw
    source, caller, called = (phone_match_key(raw[key]) for key in CARRIER_HEADERS[:3])
    if not source or any(
        raw[key].strip() and not key_value
        for key, key_value in (("Calling number", caller), ("Called number", called))
    ):
        row.issue = "Check the source and party numbers."
    elif (source == caller) == (source == called):
        row.issue = "The source must match exactly one party."
    elif raw["Direction"] not in (
        "Unknown",
        "Outgoing" if source == caller else "Incoming",
    ):
        row.issue = "Check the reported direction against the source number."
    elif (
        not re.fullmatch(r"[0-9]{1,6}", raw["Duration seconds"])
        or int(raw["Duration seconds"]) > 359999
    ):
        row.issue = "Use 0 to 359999 whole seconds for duration."
    elif any(
        raw[key] and not pattern.fullmatch(raw[key])
        for key, pattern in DEVICE_FIELDS.items()
    ):
        row.issue = "Check the source IMEI or IMSI digit string."
    # A valid clock and device still matter to other rows when this call is held.
    try:
        row.occurred_at = _timestamp(raw["Date"], zone)
    except ValueError as error:
        row.issue = row.issue or str(error)
    if not row.issue:
        seconds = int(raw["Duration seconds"])
        row.duration = timedelta(seconds=seconds)
        row.kind = "phone-call"
        row.direction = raw["Direction"].lower()
        row.identifier = called if source == caller else caller
        # Incomplete parties can still be potential duplicates, never confirmed copies.
        row.fingerprint = hashlib.sha256(
            canonical_bytes(
                [
                    "carrier",
                    source,
                    caller,
                    called,
                    row.occurred_at.isoformat(),
                    seconds,
                ]
            )
        ).hexdigest()
    return row


def check_carrier_rows(rows):
    """Hold all sides of a conflict, including the first reported value."""
    sources = set()
    values = {}
    conflicts = set()
    for row in rows:
        source = phone_match_key(row.raw.get("Source number", ""))
        if source:
            sources.add(source)
        if not source or row.occurred_at is None:
            continue
        for field, pattern in DEVICE_FIELDS.items():
            value = row.raw[field]
            if (
                pattern.fullmatch(value)
                and values.setdefault((row.occurred_at, field), value) != value
            ):
                conflicts.add(row.occurred_at)
    for row in rows:
        if row.issue:
            continue
        if len(sources) != 1:
            row.issue = "This export contains more than one source line."
        elif row.occurred_at in conflicts:
            row.issue = "Conflicting source IMEI or IMSI values at the same instant."
        if row.issue:
            row.fingerprint = ""
            row.disposition = "held"
    return sources.pop() if len(sources) == 1 else ""


def _parse_row(number, header, cells, zone, carrier):
    row = ParsedCall(number, dict(zip(header, cells, strict=False)))
    if len(cells) != len(header):
        if len(cells) > len(header):
            row.raw["Extra columns"] = cells[len(header) :]
        row.issue = (
            "This row must contain ten columns."
            if carrier
            else "This row must contain seven columns."
        )
        return row
    if carrier:
        return _carrier_call(row, zone)
    direction = row.raw["Call type"]
    service = SERVICE_PATTERN.fullmatch(row.raw["Service"])
    duration = DURATION_PATTERN.fullmatch(row.raw["Duration"])
    if direction not in ("Incoming", "Outgoing"):
        row.issue = "Call type must be Incoming or Outgoing."
    elif service is None:
        row.issue = "Service must report Phone, FaceTime Audio, or FaceTime Video."
    elif duration is None:
        row.issue = "Duration must use hours, minutes, and seconds such as 00:01:30."
    else:
        try:
            row.occurred_at = _timestamp(row.raw["Date"], zone)
        except ValueError as error:
            row.issue = str(error)
    if row.issue:
        return row
    hours, minutes, seconds = map(int, duration.groups())
    row.duration = timedelta(hours=hours, minutes=minutes, seconds=seconds)
    row.kind = "phone-call" if service[1] == "Phone" else "facetime"
    row.direction = direction.lower()
    row.identifier = _counterparty(row.raw["Number"])
    if row.identifier:
        row.fingerprint = hashlib.sha256(
            canonical_bytes(
                [
                    row.occurred_at.isoformat(),
                    row.identifier,
                    row.direction,
                    row.raw["Service"],
                    int(row.duration.total_seconds()),
                ]
            )
        ).hexdigest()
    return row


def parse_call_history(content, timezone_name, *, parser_version=PARSER_VERSION):
    """Read an already byte-bounded original and give held rows their source ordinal."""
    zone = export_zone(timezone_name)
    if not 0 < len(content) <= import_file_limit():
        raise ValidationError("Choose a CSV within the call history import size limit.")
    try:
        with io.StringIO(content.decode("utf-8-sig"), newline="") as stream:
            records = iter(BoundedCSVRecords(stream, record_limit=MAX_RECORD_CHARS))
            header = next(records, [])
            carrier = parser_version == PARSER_VERSION and set(header) == set(
                CARRIER_HEADERS
            )
            expected = CARRIER_HEADERS if carrier else HEADERS
            if len(header) != len(expected) or set(header) != set(expected):
                raise ValidationError(
                    "Use the handset or carrier call history CSV columns."
                )
            for number, cells in enumerate(records, 2):
                if number > MAX_ROWS + 1:
                    raise ValidationError(
                        "Import up to 20,000 call history rows at a time."
                    )
                if not cells:
                    continue
                if any(
                    len(value) > MAX_FIELD_CHARS or "\0" in value for value in cells
                ):
                    raise ValidationError(
                        "The CSV contains an oversized field or null character."
                    )
                yield _parse_row(number, header, cells, zone, carrier)
    except CSVRecordLimitExceeded:
        raise ValidationError("The CSV contains an oversized record.") from None
    except UnicodeDecodeError, csv.Error:
        raise ValidationError("Use a well-formed UTF-8 CSV.") from None
