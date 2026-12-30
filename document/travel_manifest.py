"""One fixed, single-line CSV layout. Never infer a clock or person from a name."""

import csv
import re
from datetime import UTC, date, datetime
from io import StringIO

from django.core.exceptions import ValidationError

from core.csv_import import BoundedCSVRecords, CSVRecordLimitExceeded

VERSION = "travel-manifest-csv.v1"
HEADERS = ["Reference", "Traveler", "From", "To", "Departure", "Arrival"]
MAX_BYTES = 32 * 1024
MAX_ROWS = 25
MAX_FIELD = 160
MAX_RECORD = 2048
DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
STAMP = re.compile(
    DATE + r"T(?:[01][0-9]|2[0-3]):[0-5][0-9](?P<seconds>:[0-5][0-9])?"
    r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))"
)


def _time(text):
    """Keep a day as a day, convert an explicit offset at its original precision."""
    try:
        if re.fullmatch(DATE, text):
            return date.fromisoformat(text).isoformat()
        match = STAMP.fullmatch(text)
        if match and not text.endswith("-00:00"):
            moment = datetime.fromisoformat(text).astimezone(UTC)
            precision = "seconds" if match["seconds"] else "minutes"
            return moment.isoformat(timespec=precision).removesuffix("+00:00") + "Z"
    except ValueError, OverflowError:
        pass
    return ""


def interpret(cells, *, hold=False):
    if type(cells) is not list or len(cells) != len(HEADERS):
        raise ValidationError("Each row must have six cells, including empty cells.")
    if any(
        type(value) is not str
        or len(value) > MAX_FIELD
        or re.search(r"[\x00-\x1f\x7f]", value)
        for value in cells
    ):
        raise ValidationError(
            "Use up to 160 characters per cell, without control characters."
        )
    reference, traveler, _, _, start, end = cells
    departure, arrival = _time(start), _time(end)
    if not reference.strip() or not traveler.strip():
        status, reason = "Rejected", "A reference and traveler are required."
    elif (start and not departure) or (end and not arrival):
        status, reason = (
            "Held",
            "Check the date and explicit UTC offset for each supplied time.",
        )
    elif not (departure or arrival):
        status, reason = "Held", "Neither departure nor arrival is supplied."
    elif (
        departure.endswith("Z")
        and arrival.endswith("Z")
        and datetime.fromisoformat(arrival) < datetime.fromisoformat(departure)
    ):
        status, reason = "Held", "Arrival precedes departure in UTC."
    elif hold:
        status, reason = "Held", "Held by the reviewer."
    else:
        status, reason = (
            "Included",
            "The reference, traveler and supplied dates follow this layout.",
        )
    return dict(
        cells=cells, departure=departure, arrival=arrival, status=status, reason=reason
    )


def parse(content):
    if len(content) > MAX_BYTES:
        raise ValidationError("Travel manifests support up to 32 KiB.")
    try:
        records = iter(
            BoundedCSVRecords(
                StringIO(content.decode("utf-8-sig"), newline=""),
                record_limit=MAX_RECORD,
            )
        )
        if next(records, None) != HEADERS:
            raise ValidationError(
                "Expected these six columns in order — " + ", ".join(HEADERS) + "."
            )
        rows = []
        for cells in records:
            if len(rows) >= MAX_ROWS:
                raise ValidationError("Review up to 25 data rows in one manifest.")
            rows.append(interpret(cells))
    except UnicodeDecodeError, csv.Error, CSVRecordLimitExceeded:
        raise ValidationError(
            "Use UTF-8 CSV with valid quoting and up to 2,048 characters per row."
        ) from None
    if not rows:
        raise ValidationError("Include at least one traveler after the header.")
    return rows


def validate_rows(rows):
    """Reproduce the versioned interpretation, including voluntary holds."""
    if type(rows) is not list or not 1 <= len(rows) <= MAX_ROWS:
        raise ValidationError("Invalid travel manifest row count.")
    included = 0
    for row in rows:
        if type(row) is not dict or row != interpret(
            row.get("cells"), hold=row.get("status") == "Held"
        ):
            raise ValidationError(
                "The saved interpretation does not match the reported cells."
            )
        included += row["status"] == "Included"
    if not included:
        raise ValidationError("Include at least one traveler before publishing.")


def explain(row):
    """Produce the six cell readings from a verified source row."""
    for column, (label, literal) in enumerate(
        zip(HEADERS, row["cells"], strict=True), start=1
    ):
        value = literal if literal.strip() else "Not supplied"
        if column <= 4:
            rule = (
                "Reference as text",
                "Reported name only",
                "Reported origin",
                "Reported destination",
            )[column - 1]
        else:
            result = row[label.lower()]
            if not literal:
                rule = "No time inferred"
            elif not result:
                rule, value = "Date or offset required", "Unresolved"
            elif result.endswith("Z"):
                rule, value = "Explicit offset converted to UTC", result
            else:
                rule, value = "Calendar date only, no time or zone", result
        yield {
            "column": column,
            "label": label,
            "literal": literal,
            "rule": rule,
            "value": value,
        }
