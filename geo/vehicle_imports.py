"""Bounded, deterministic parsing of vehicle location CSV exports."""

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError

from core.csv_import import (
    BoundedCSVRecords,
    BoundedCSVStream,
    CSVByteLimitExceeded,
    CSVRecordLimitExceeded,
    utc_candidates,
)
from core.storage import private_file

HEADERS = (
    "Asset",
    "Serial Number",
    "Address",
    "Speed",
    "Heading",
    "Trigger",
    "Time Summary",
    "Created Time",
    "Received Time",
)
MITRAIL_HISTORY_HEADERS = (
    "Asset",
    "Serial Number",
    "Address",
    "Speed",
    "Heading",
    "Trigger",
    "Longitude",
    "Latitude",
    "Created Time",
    "Received Time",
)
MITRAIL_HISTORY_OPTIONAL_HEADERS = {"Gps Age", "Time Summary"}
MAX_ROWS = 100_000
MAX_BYTES = 100 * 1024 * 1024
MAX_RECORD_CHARS = 64 * 1024
MAX_GROUPS = 100
PARSER_VERSION = "asset-location.v3"
MITRAIL_HISTORY_PARSER_VERSION = "mitrail-detailed-history.v1"
SUPPORTED_PARSER_VERSIONS = {"asset-location.v1", "asset-location.v2", PARSER_VERSION}


@dataclass
class ImportRow:
    number: int
    raw: dict
    values: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)

    @property
    def asset(self):
        return self.raw.get("Asset", "")

    @property
    def serial(self):
        return self.raw.get("Serial Number", "")

    @property
    def group(self):
        return (self.asset, self.serial)

    @property
    def fingerprint(self):
        return row_fingerprint(self.raw)


def row_fingerprint(raw):
    return hashlib.sha256(
        json.dumps(raw, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def parse_timestamp(value, timezone_name, *, parser_version):
    formats = ("%Y-%m-%d, %I:%M:%S %p",)
    examples = "2026-09-16, 2:57:22 PM"
    if parser_version not in ("asset-location.v1", "asset-location.v2"):
        formats += ("%Y-%m-%d %H:%M:%S",)
        examples += " or 2026-09-16 14:57:22"
    value = value.strip()
    for timestamp_format in formats:
        try:
            local = datetime.strptime(value, timestamp_format)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"Use a timestamp such as {examples}.")
    candidates = utc_candidates(local, ZoneInfo(timezone_name))
    if len(candidates) != 1:
        raise ValueError(
            "This local time is ambiguous or does not exist in the export timezone. "
            "Obtain an export with unambiguous times before importing."
        )
    return candidates.pop()


def iter_csv(
    original,
    timezone_name,
    *,
    expected_sha256=None,
    expected_size=None,
    parser_version=PARSER_VERSION,
):
    """Yield one interpreted record at a time; verify retained bytes at EOF."""
    if parser_version not in SUPPORTED_PARSER_VERSIONS:
        raise ValidationError("This import uses an unsupported parser version.")
    yield from _iter_csv(
        original, timezone_name, expected_sha256, expected_size, parser_version
    )


def iter_mitrail_history(
    original, timezone_name, *, expected_sha256=None, expected_size=None
):
    """Read Detailed History points with the original cells and row number."""
    for row in _iter_csv(
        original,
        timezone_name,
        expected_sha256,
        expected_size,
        MITRAIL_HISTORY_PARSER_VERSION,
        detailed_history=True,
    ):
        yield {
            "row_number": row.number,
            "raw_cells": row.raw,
            "asset": row.asset,
            "serial_number": row.serial.strip(),
            "errors": row.errors,
            **row.values,
        }


def _validate_header(header, *, detailed_history):
    fields = set(header)
    if detailed_history:
        required = set(MITRAIL_HISTORY_HEADERS)
        if (
            len(header) != len(fields)
            or not required <= fields <= required | MITRAIL_HISTORY_OPTIONAL_HEADERS
        ):
            raise ValidationError(
                "Use miTrail's Asset Location - Detailed History CSV with "
                "Latitude and Longitude enabled."
            )
    elif len(header) != len(HEADERS) or fields != set(HEADERS):
        raise ValidationError("Use the nine-column Asset Location CSV export.")


def _parse_coordinates(row):
    for column, limit in (("Latitude", 90), ("Longitude", 180)):
        raw = row.raw[column].strip()
        if re.fullmatch(r"[+-]?[0-9]{1,3}(?:\.[0-9]+)?", raw):
            value = Decimal(raw)
            if -limit <= value <= limit:
                row.values[column.lower()] = value
                continue
        row.errors.append(f"{column} must be a decimal degree within ±{limit}.")


def _iter_csv(
    original,
    timezone_name,
    expected_sha256,
    expected_size,
    parser_version,
    *,
    detailed_history=False,
):
    missing_speeds = ("",) if parser_version == "asset-location.v1" else ("", "-")
    bounded = BoundedCSVStream(
        original, byte_limit=min(MAX_BYTES, settings.PANDECT_MAX_FILE_BYTES)
    )
    with io.TextIOWrapper(
        io.BufferedReader(bounded), encoding="utf-8-sig", newline=""
    ) as text:
        records = iter(BoundedCSVRecords(text, record_limit=MAX_RECORD_CHARS))
        count = 0
        try:
            header = next(records, [])
            _validate_header(header, detailed_history=detailed_history)
            for number, cells in enumerate(records, 2):
                if not cells:
                    continue
                count += 1
                if count > MAX_ROWS:
                    raise ValidationError(
                        "Import up to 100,000 observations in one CSV."
                    )
                if any("\x00" in value for value in cells):
                    raise ValidationError(
                        "The CSV contains unsupported null characters."
                    )
                row = ImportRow(number, dict(zip(header, cells, strict=False)))
                if len(cells) != len(header):
                    row.errors.append(
                        f"This row must contain exactly {len(header)} columns."
                        if detailed_history
                        else "This row must contain exactly nine columns."
                    )
                    yield row
                    continue
                for name, value in row.raw.items():
                    limit = (
                        20000
                        if name == "Address"
                        else 2000
                        if name == "Trigger"
                        else 255
                    )
                    if len(value) > limit:
                        row.errors.append(f"{name} exceeds {limit:,} characters.")
                if detailed_history:
                    if not row.serial.strip():
                        row.errors.append("A device serial number is required.")
                    _parse_coordinates(row)
                else:
                    if not row.asset.strip() and not row.serial.strip():
                        row.errors.append(
                            "An asset label or serial number is required."
                        )
                    if not row.raw["Address"].strip():
                        row.errors.append("A reported address is required.")
                row.values["address"] = row.raw["Address"]
                for column, name in (
                    ("Created Time", "observed_at"),
                    ("Received Time", "received_at"),
                ):
                    if column == "Received Time" and not row.raw[column].strip():
                        row.values[name] = None
                        continue
                    try:
                        row.values[name] = parse_timestamp(
                            row.raw[column],
                            timezone_name,
                            parser_version=parser_version,
                        )
                    except ValueError as error:
                        row.errors.append(f"{column}: {error}")
                speed = row.raw["Speed"].strip()
                row.values["speed_kmh"] = None
                if speed not in missing_speeds:
                    match = re.fullmatch(r"(\d{1,6}(?:\.\d{1,3})?)\s*km/h", speed)
                    if match:
                        row.values["speed_kmh"] = Decimal(match[1])
                    else:
                        row.errors.append(
                            "Speed must be a nonnegative km/h value, or blank."
                        )
                heading = row.raw["Heading"].strip().upper()
                if heading and heading not in {
                    "N",
                    "NE",
                    "E",
                    "SE",
                    "S",
                    "SW",
                    "W",
                    "NW",
                }:
                    row.errors.append(
                        "Heading must be N, NE, E, SE, S, SW, W, NW, or blank."
                    )
                if detailed_history:
                    row.values["heading"] = heading
                yield row
        except CSVByteLimitExceeded:
            raise ValidationError(
                "Choose a CSV within the import size limit."
            ) from None
        except CSVRecordLimitExceeded:
            raise ValidationError("The CSV contains an oversized record.") from None
        except UnicodeDecodeError:
            raise ValidationError(
                "Save the CSV as UTF-8 and select it again."
            ) from None
        except csv.Error:
            raise ValidationError(
                "The CSV is malformed or contains an oversized field."
            ) from None
    if not count:
        raise ValidationError("The CSV contains no observations.")
    if expected_sha256 is not None and (
        bounded.digest.hexdigest() != expected_sha256 or bounded.size != expected_size
    ):
        raise ValidationError(
            "The source CSV failed its integrity check. Restore its original bytes."
        )


def iter_import(batch):
    with private_file(batch.document, batch.case_id).open("rb") as original:
        yield from iter_csv(
            original,
            batch.timezone,
            expected_sha256=batch.document.sha256,
            expected_size=batch.document.byte_size,
            parser_version=batch.parser_version,
        )
