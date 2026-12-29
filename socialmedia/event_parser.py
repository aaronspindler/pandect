"""Read literal fields from one schema.org Event. Never expand linked data."""

import json
import re
from datetime import datetime

MAX_CHARACTERS = 32_768
FIELDS = {
    "name": "Title",
    "@id": "Event identifier",
    "organizer": "Organizer",
    "location": "Venue",
    "eventStatus": "Status",
    "previousStartDate": "Previous start",
    "startDate": "Reported start",
    "endDate": "Reported end",
}
SCHEMAS = ("https://schema.org", "http://schema.org")
SEPARATOR = re.compile(r"[ \n\r\t:,]*")
DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?"
)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid(value):
    raise ValueError


def _members(text, start):
    """Walk an already validated object to locate its literal character ranges."""
    decoder = json.JSONDecoder()
    cursor = start + 1
    while True:
        cursor = SEPARATOR.match(text, cursor).end()
        if text[cursor] == "}":
            return
        key, cursor = decoder.raw_decode(text, cursor)
        start = SEPARATOR.match(text, cursor).end()
        value, end = decoder.raw_decode(text, start)
        yield key, value, start, end
        cursor = end


def _read(text):
    record = json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid)
    if (
        not isinstance(record, dict)
        or record.get("@type") != "Event"
        or record.get("@context")
        not in (*SCHEMAS, "https://schema.org/", "http://schema.org/")
        or "@graph" in record
        or "name" not in record
    ):
        raise ValueError
    fields = {}
    for key, value, start, end in _members(text, text.index("{")):
        if key not in FIELDS:
            continue
        if key in ("organizer", "location") and isinstance(value, dict):
            if "@context" in value or "name" not in value:
                raise ValueError
            _, value, start, end = next(
                part for part in _members(text, start) if part[0] == "name"
            )
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 1024
            or "\x00" in value
        ):
            raise ValueError
        value.encode("utf-8")
        if key in ("startDate", "endDate", "previousStartDate"):
            if not DATE.fullmatch(value):
                raise ValueError
            datetime.fromisoformat(value)
        fields[key] = {"value": value, "start": start, "end": end}
    return fields


def parse(operation, content, options):
    try:
        text = content.decode()
        if len(text) > MAX_CHARACTERS:
            raise ValueError
        return {"fields": _read(text)}
    except ValueError, RecursionError:
        return {
            "unsupported": "Expected one supported Event JSON-LD object with a title."
        }
