"""Interpret investigator-confirmed rows at an explicitly timed image event."""

import re
from datetime import UTC, datetime, timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

MAX_TEXT = 8192
MAX_ROWS = 12
RESOURCE_KINDS = (
    ("vehicle", "Vehicle"),
    ("phone", "Phone number"),
    ("account", "Account"),
    ("badge", "Badge"),
    ("address", "Address"),
)


def source_lines(body):
    """Number physical lines, keeping Python offsets for the original reader."""
    if len(body) > MAX_TEXT:
        raise ValidationError("Choose a Text original of at most 8,192 characters.")
    lines = []
    start = 0
    for number, value in enumerate(body.splitlines(keepends=True), 1):
        quote = value.splitlines()[0]
        if quote.strip():
            if len(quote) > 500 or len(lines) >= MAX_ROWS:
                raise ValidationError(
                    "Use up to 12 nonblank lines of at most 500 characters each."
                )
            lines.append(
                {
                    "number": number,
                    "quote": quote,
                    "start": start,
                    "end": start + len(quote),
                }
            )
        start += len(value)
    if not lines:
        raise ValidationError(
            "Choose a Text original with at least one assignment line."
        )
    return lines


def _offset(value):
    match = re.fullmatch(r"([+-])([0-9]{2}):([0-5][0-9])", value)
    if match and value != "-00:00":
        minutes = int(match[2]) * 60 + int(match[3])
        if minutes <= 14 * 60:
            return timedelta(minutes=minutes if match[1] == "+" else -minutes)
    raise ValidationError(
        "Enter the UTC offset for this clock, for example +00:00 or -04:00."
    )


def _time(value, offset):
    """Return the start and precision of the stated reading on a common UTC scale."""
    if re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}( (?:[01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9])?)?",
        value,
    ):
        try:
            lower = datetime.fromisoformat(value).replace(tzinfo=UTC) - offset
            step = {10: 86400, 16: 60, 19: 1}[len(value)]
            return lower, lower + timedelta(seconds=step)
        except ValueError, OverflowError:
            pass
    raise ValidationError(
        "Use YYYY-MM-DD with an optional 24-hour time such as 18:03 or 18:03:10."
    )


def event_window(at, until, offset):
    delta = _offset(offset)
    start, end = _time(at, delta)
    if until:
        end, _ = _time(until, delta)
        if end <= start:
            raise ValidationError("The event end must follow its start.")
    return start, end


def _coverage(row, offset, event):
    if row["use"] != "assignment":
        return "Unclear" if row["use"] == "unknown" else "Excluded"
    event_start, event_end = event
    # Clock boundaries take effect at the first instant of the indicated
    # minute or second. A date without a time can change anywhere that day.
    start, last_start = _time(row["start"], offset)
    if len(row["start"]) > 10:
        last_start = start
    end = None
    if row["end"] != "open":
        end, last_end = _time(row["end"], offset)
        if len(row["end"]) > 10:
            last_end = end
        if last_end <= start:
            raise ValidationError("An assignment must end after it starts.")
        if last_end <= event_start:
            return "Outside"
    if start >= event_end:
        return "Outside"
    if last_start <= event_start and (end is None or event_end <= end):
        return "Covers"
    return "Possible"


def classify(rows, offset, event):
    """Never resolve a disputed assignment by combining independent accounts."""
    delta = _offset(offset)
    matches = [_coverage(row, delta, event) for row in rows]
    if "Unclear" in matches or all(match == "Excluded" for match in matches):
        answer = "Incomplete account"
    elif "Possible" in matches:
        answer = "No single assignment"
    elif matches.count("Covers") > 1:
        answer = "Overlapping assignments"
    elif "Covers" in matches:
        row = rows[matches.index("Covers")]
        answer = (
            f"{row['name']} · {row['role']}"
            if row["name"] != "?"
            else "Assignee unknown"
        )
    else:
        answer = "No covering assignment"
    return {"answer": answer, "matches": matches}


def cutoff(value):
    if not value:
        return None
    if len(value) != 19:
        raise ValidationError("Enter the review cutoff in UTC as YYYY-MM-DD HH:MM:SS.")
    return _time(value, timedelta())[1] - timedelta(microseconds=1)


def pin(item):
    return [str(item.pk), item.sha256, item.created_at.astimezone(UTC).isoformat()]


def _check_fields(entry, names):
    if (
        not isinstance(entry, dict)
        or set(entry) != set(names)
        or any(
            not isinstance(value, str) or value.strip() != value or len(value) > 100
            for value in entry.values()
        )
    ):
        raise ValidationError("Check the recorded assignment details.")


def assess(review):
    """Validate and recompute each account from its exact reviewed inputs."""
    data = review.snapshot
    if (
        not isinstance(data, dict)
        or set(data) != {"method", "sources", "clock", "schedule", "report"}
        or data["method"] != "assignment-v1"
        or review.kind not in dict(RESOURCE_KINDS)
        or not isinstance(review.resource, str)
        or not review.resource.strip()
        or review.resource != review.resource.strip()
        or len(review.resource) > 100
    ):
        raise ValidationError("Check the resource and method.")
    clock = data["clock"]
    _check_fields(
        clock,
        ("at", "until", "event_offset", "schedule_offset", "report_offset", "through"),
    )
    event = event_window(clock["at"], clock["until"], clock["event_offset"])
    through = cutoff(clock["through"])
    originals = [review.event, review.schedule, review.report]
    if (
        review.schedule_id == review.report_id
        or any(item.case_id != review.case_id for item in originals)
        or data["sources"] != [pin(item) for item in originals]
    ):
        raise ValidationError(
            "Choose an image and two different Text originals from this case."
        )
    reviewed_at = review.created_at or timezone.now()
    if any(item.created_at > reviewed_at for item in originals):
        raise ValidationError("An original was added after this review.")
    if through and any(item.created_at > through for item in originals):
        raise ValidationError("An original was added after the selected cutoff.")
    if through and through > reviewed_at:
        raise ValidationError("The cutoff cannot follow the review.")
    results = []
    for key, label in (("schedule", "Scheduled"), ("report", "Reported")):
        item = getattr(review, key)
        lines = source_lines(item.body)
        rows = data[key]
        if not isinstance(rows, list) or len(lines) != len(rows):
            raise ValidationError("Review every nonblank source line.")
        for row in rows:
            if row in ({"use": "unknown"}, {"use": "other"}):
                continue
            _check_fields(row, ("use", "name", "role", "start", "end"))
            if row["use"] != "assignment" or not all(row.values()):
                raise ValidationError(
                    "Confirm the assignee, role, start and end of each assignment."
                )
        offset = clock[key + "_offset"]
        result = classify(rows, offset, event)
        for line, row, status in zip(lines, rows, result["matches"], strict=True):
            line.update(reading=row, status=status)
        results.append(
            {
                "key": key,
                "label": label,
                "source": item,
                "offset": offset,
                "answer": result["answer"],
                "covering": [
                    line for line in lines if line["status"] in {"Covers", "Possible"}
                ],
                "lines": lines,
            }
        )
    return results
