"""Conservative calendar readings of quoted weekdays and explicit corrections."""

import re
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from core.csv_import import utc_candidates
from core.evidence.source_clocks import message_event_time
from document.email_parser import is_email_filename

WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
NEXT_WEEKDAY = re.compile(rf"next[ \t]{{1,8}}({'|'.join(WEEKDAYS)})", re.I | re.ASCII)
CORRECTION = re.compile(r"\bcorrection[ \t]*[:,-][^.!?\r\n]{0,120}\Z", re.I)
CLOCK = re.compile(
    r"[ \t]+at[ \t]+([01]\d:[0-5]\d|2[0-3]:[0-5]\d)(?=[.!?,;]|\s*$)", re.I | re.ASCII
)


def correction_start(text, start, end):
    """Only an explicit correction marker in this sentence and a valid ISO day."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text[start:end]):
        return None
    try:
        date.fromisoformat(text[start:end])
    except ValueError:
        return None
    match = CORRECTION.search(text, max(0, start - 140), start)
    return match.start() if match else None


def occurrence(source, item, *, correction=False):
    """Quote the exact date wording, including a supported adjoining local clock."""
    anchor = item["anchors"][0]
    start, end = anchor["start"], anchor["end"]
    if correction:
        start = correction_start(source.text, start, end)
        if start is None:
            return None
    elif not NEXT_WEEKDAY.fullmatch(item["text"]):
        return None
    clock = CLOCK.match(source.text, end)
    if clock:
        end = clock.end()
    return {
        "quote": source.text[start:end],
        "anchor": source.anchor(start=start, end=end),
        "date_text": item["text"],
        "local_clock": clock[1] if clock else "",
        "source_sha256": (source.attachment or source.item).sha256,
        "text_sha256": item["values"]["text_sha256"],
    }


def _source_clock(source, zone):
    if source.kind == "text-message" and (instant := message_event_time(source.item)):
        try:
            local = instant.astimezone(zone)
        except OverflowError:
            return None
        return {"role": "Reported message time", "local": local.isoformat()}
    if (
        source.kind != "document"
        or not source.derived_result_id
        or not is_email_filename(source.item.original_filename)
    ):
        return None
    # The local date belongs to the sender's explicit offset. Never read a quoted
    # Date line in the body, guess a missing offset, or use file acquisition time.
    headers, _, _ = source.text.partition("\n\n")
    dates = list(re.finditer(r"^Date: (.*)$", headers, re.M))
    if len(dates) != 1 or len(dates[0][1]) > 128:
        return None
    field = dates[0]
    try:
        instant = parsedate_to_datetime(field[1])
    except ValueError, OverflowError:
        return None
    if instant.tzinfo is None:
        return None
    return {
        "role": "Email Date header",
        "local": instant.isoformat(),
        "quote": field[0],
        "anchor": source.anchor(start=field.start(), end=field.end()),
    }


def _readings(day, clock, zone, basis):
    candidate = {"basis": basis, "date": day.isoformat(), "precision": "day"}
    if not clock:
        return [candidate]
    local = datetime.combine(day, time.fromisoformat(clock))
    try:
        instants = sorted(utc_candidates(local, zone))
    except OverflowError:
        return [candidate]
    if not instants:
        return [candidate | {"skipped_clock": clock}]
    return [
        candidate
        | {
            "precision": "minute",
            "local": instant.astimezone(zone).isoformat(timespec="minutes"),
            "utc": instant.isoformat(timespec="minutes"),
            "ambiguous": len(instants) > 1,
        }
        for instant in instants
    ]


def interpretations(claim, correction, timezone):
    zone = ZoneInfo(timezone)
    clock = _source_clock(claim["source"], zone)
    wording = claim["wording"]
    candidates = []
    if clock:
        reference = datetime.fromisoformat(clock["local"]).date()
        weekday = NEXT_WEEKDAY.fullmatch(wording["date_text"])[1].lower()
        days = (WEEKDAYS.index(weekday) - reference.weekday()) % 7 or 7
        for offset, basis in (
            (days, "First matching weekday"),
            (days + 7, "One week later"),
        ):
            if (date.max - reference).days >= offset:
                candidates.extend(
                    _readings(
                        reference + timedelta(days=offset),
                        wording["local_clock"],
                        zone,
                        basis,
                    )
                )
    if correction:
        candidates.extend(
            _readings(
                date.fromisoformat(correction["wording"]["date_text"]),
                correction["wording"]["local_clock"],
                zone,
                "Dated correction",
            )
        )
    return {
        "version": 1,
        "claim": wording,
        "clock": clock,
        "correction": correction["wording"] if correction else None,
        "correction_clock": _source_clock(correction["source"], zone)
        if correction
        else None,
        "timezone": timezone,
        "candidates": candidates,
    }
