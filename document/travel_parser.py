"""A single supplied flight layout and a literal, optional JSON-LD comparison."""

import json
import re
from datetime import datetime

from document.email_parser import _header_text, _HTMLText, parse_email

# The first line identifies this layout. Each message describes a single leg.
LABELS = {
    "date": "Message date",
    "status": "Status",
    "departure": "Departure",
    "arrival": "Arrival",
    "leg": "Leg",
    "flight": "Flight",
    "origin": "From",
    "destination": "To",
    "airline": "Airline",
    "booking": "Booking reference",
    "traveler": "Traveler",
}
PATHS = {
    "booking": "reservationNumber",
    "status": "reservationStatus",
    "traveler": "underName.name",
    "airline": "reservationFor.airline.name",
    "flight": "reservationFor.flightNumber",
    "origin": "reservationFor.departureAirport.iataCode",
    "destination": "reservationFor.arrivalAirport.iataCode",
    "departure": "reservationFor.departureTime",
    "arrival": "reservationFor.arrivalTime",
}
STATUSES = ("Confirmed", "Amended", "Cancelled")
LEG = re.compile(r"([1-9]|1[0-2]) of ([1-9]|1[0-2])")
SCHEMAS = ("http://schema.org", "https://schema.org")
# email.headerregistry can normalize malformed offsets and short numeric years.
MESSAGE_DATE = re.compile(
    r"(?:(?P<day>[A-Z]{3}), )?[0-9]{1,2} [A-Z]{3} (?P<year>[0-9]{4}) "
    r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})? [+-](?:[01][0-9]|2[0-3])[0-5][0-9]",
    re.ASCII | re.IGNORECASE,
)
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SCHEDULE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def scheduled(value):
    if not value.endswith("-00:00") and SCHEDULE.fullmatch(value):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return None


def _unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _literal(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 256
        or "\0" in value
    ):
        raise ValueError
    value.encode()
    return value


def _structured(raw, notes):
    if len(raw) > 32_768:
        raise ValueError
    data = json.loads(raw, object_pairs_hook=_unique_object)
    if (
        not isinstance(data, dict)
        or data.get("@type") != "FlightReservation"
        or data.get("@context") not in (*SCHEMAS, *(s + "/" for s in SCHEMAS))
        or "@graph" in data
        or not isinstance(data.get("reservationFor"), dict)
        or data["reservationFor"].get("@type") != "Flight"
    ):
        raise ValueError
    # Count discarded branches without retaining arbitrary keys or values.
    unused = {}
    fields = {}
    for key, path in PATHS.items():
        current = data
        for name in path.split("."):
            if (
                not isinstance(current, dict)
                or current is not data
                and "@context" in current
            ):
                raise ValueError
            if name not in current:
                break
            unused.setdefault(
                id(current), set(current) - {"@context", "@type"}
            ).discard(name)
            current = current[name]
        else:
            fields[key] = _literal(current)
    if not fields:
        raise ValueError
    if count := sum(map(len, unused.values())):
        notes.append(f"Other markup fields skipped · {count}.")
    return fields


class ReservationHTML(_HTMLText):
    """Use the same visible text as the email reader. Do not evaluate scripts."""

    def __init__(self):
        super().__init__()
        self.blocks = []
        self.reading = False

    def handle_starttag(self, tag, attrs):
        if tag == "script" and any(
            name == "type" and (value or "").lower() == "application/ld+json"
            for name, value in attrs
        ):
            self.reading = len(attrs) == 1 and self.excluded in ([], ["head"])
            self.blocks.append("")
        super().handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self.reading:
            self.blocks[-1] += data
        super().handle_data(data)

    def handle_endtag(self, tag):
        if tag == "script":
            self.reading = False
        super().handle_endtag(tag)

    def reservation(self, notes):
        if self.blocks:
            try:
                if self.reading or len(self.blocks) != 1:
                    raise ValueError
                return _structured(self.blocks[0], notes)
            except ValueError, RecursionError:
                notes.append("Unsupported or ambiguous reservation markup was skipped.")
        return {}


def _same(key, visible, markup):
    if key in ("departure", "arrival") and scheduled(visible):
        return scheduled(visible) == scheduled(markup)
    if key == "status" and visible in ("Confirmed", "Cancelled"):
        return (
            any(
                markup in (f"{base}/{visible}", f"{base}/Reservation{visible}")
                for base in SCHEMAS
            )
            or visible == markup
        )
    return visible == markup


def extract(message, body, part, html, *, reliable, skipped):
    """Address fields by decoded body line or by path in one inline object."""
    fields, notes = {}, []
    dates = message.get_all("Date", [])
    order = None
    if len(dates) == 1:
        raw = next(
            _header_text(value)
            for key, value in message.raw_items()
            if key.lower() == "date"
        )
        if len(raw) <= 256:
            fields["date"] = {"value": raw, "header": "Date"}
            stamp = dates[0].datetime
            literal = MESSAGE_DATE.fullmatch(" ".join(raw.split()))
            if (
                stamp
                and stamp.tzinfo
                and not dates[0].defects
                and literal
                and int(literal["year"]) == stamp.year
                and (
                    not literal["day"]
                    or literal["day"].lower() == WEEKDAYS[stamp.weekday()]
                )
            ):
                order = stamp.isoformat()
    if not order:
        notes.append("A single reliable message date with an offset is unavailable.")
    if skipped:
        notes.append(f"{skipped} other MIME parts skipped. Check the original email.")
    lines = body.splitlines()
    if (
        not reliable
        or not part
        or not lines
        or lines[0].strip() != "Flight itinerary"
        or len(lines) > 128
    ):
        notes.append("No supported flight itinerary body. Check the original.")
        return {"fields": fields, "notes": notes, "order": order, "supported": False}

    labels = {label: key for key, label in LABELS.items() if key != "date"}
    unclear = set()
    ignored = 0
    for line_number, line in enumerate(lines[1:], 2):
        if not line.strip():
            continue
        label, sep, value = line.partition(":")
        key = labels.get(label.strip())
        if not key or not sep:
            ignored += 1
            continue
        try:
            if key in fields or key in unclear:
                raise ValueError
            fields[key] = {
                "value": _literal(value.strip()),
                "line": line_number,
                "part": part,
            }
        except ValueError:
            unclear.add(key)
            fields.pop(key, None)
    if ignored:
        notes.append(f"Other body lines skipped · {ignored}.")
    if unclear:
        notes.append(
            "Repeated or invalid fields skipped · "
            + ", ".join(sorted(LABELS[k] for k in unclear))
        )
    if not fields.keys() - {"date"}:
        notes.append("No recognized flight fields in the wording.")
        return {"fields": fields, "notes": notes, "order": order, "supported": False}
    markup = html.reservation(notes) if html else {}
    for key, value in markup.items():
        cell = fields.setdefault(key, {"part": part})
        cell.update(markup=value, path=PATHS[key])
        if "value" in cell:
            cell["conflict"] = not _same(key, cell["value"], value)
    missing = [
        label
        for key, label in LABELS.items()
        if key != "date" and "value" not in fields.get(key, {})
    ]
    if missing:
        notes.append("Missing wording · " + ", ".join(missing))
    return {"fields": fields, "notes": notes, "order": order, "supported": True}


def parse(operation, content, options):
    return parse_email(content, travel=True).get(
        "travel",
        {
            "fields": {},
            "notes": ["No readable message headers."],
            "supported": False,
            "order": None,
        },
    )
