"""Source-clock dates and a small, bounded subset of iCalendar recurrence."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_DAYS = 93
MAX_STARTS = 256
UNSUPPORTED = "This recurrence rule is outside the supported daily and weekly patterns."


class CalendarGap(ValueError):
    """A fixed description safe to display beside the literal source."""


@dataclass(frozen=True)
class Stamp:
    value: date | datetime
    zone: str = ""

    @property
    def day(self):
        return self.value.date() if isinstance(self.value, datetime) else self.value

    @property
    def clock(self):
        return type(self.value), self.zone

    def on(self, day):
        if isinstance(self.value, datetime):
            return Stamp(datetime.combine(day, self.value.time()), self.zone)
        return Stamp(day)

    def utc(self):
        local = self.value.replace(tzinfo=ZoneInfo(self.zone))
        instant = local.astimezone(UTC)
        if instant.astimezone(local.tzinfo).replace(tzinfo=None) != self.value:
            # A recurrence can land in a spring clock gap.
            return None
        return instant.replace(tzinfo=None)

    def before(self, end):
        if self.zone and end.zone:
            return self.utc() < end.utc()
        return self.clock == end.clock and self.value < end.value

    def label(self):
        if not isinstance(self.value, datetime):
            return f"{self.value} · All day"
        text = self.value.isoformat(
            " ", timespec="seconds" if self.value.second else "minutes"
        )
        if not self.zone:
            return f"{text} · No time zone supplied"
        if self.zone == "UTC":
            return f"{text} UTC"
        offset = self.value.replace(tzinfo=ZoneInfo(self.zone)).strftime("%:z")
        return f"{text} · {self.zone} (UTC{offset})"


def stamp(value, params):
    zone = params.get("TZID", "")
    kind = params.get("VALUE", "DATE-TIME").upper()
    if set(params) - {"TZID", "VALUE"}:
        raise CalendarGap(
            "Unsupported date parameters, such as a change to all later instances."
        )
    if kind == "DATE" and "TZID" not in params and re.fullmatch(r"[0-9]{8}", value):
        return Stamp(date.fromisoformat(value))
    if kind != "DATE-TIME" or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z?", value):
        raise CalendarGap("A date or time could not be read.")
    if "TZID" in params:
        if (
            value.endswith("Z")
            or len(zone) > 128
            or not re.fullmatch(r"[\w+-]+(?:/[\w+-]+)*", zone, re.ASCII)
        ):
            raise CalendarGap("A time zone is ambiguous or unsupported.")
    elif value.endswith("Z"):
        zone = "UTC"
    point = Stamp(datetime.fromisoformat(value.removesuffix("Z")), zone)
    try:
        if zone and point.utc() is None:
            raise CalendarGap("A supplied time falls in a daylight-saving gap.")
    except ZoneInfoNotFoundError, OSError:
        raise CalendarGap("A supplied time zone is unavailable locally.") from None
    return point


def _pattern(value, start):
    parts = {}
    for part in value.upper().split(";"):
        key, _, raw = part.partition("=")
        if not raw or key in parts:
            raise CalendarGap(UNSUPPORTED)
        parts[key] = raw
    freq = parts.pop("FREQ", "")
    interval = parts.pop("INTERVAL", "1")
    count = parts.pop("COUNT", None)
    until = parts.pop("UNTIL", None)
    weekdays = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
    days = (
        parts.pop("BYDAY", weekdays[start.day.weekday()]).split(",")
        if freq == "WEEKLY"
        else []
    )
    if (
        parts
        or freq not in {"DAILY", "WEEKLY"}
        or not re.fullmatch("[1-9][0-9]{0,5}", interval)
        or (count and (until or not re.fullmatch("[1-9][0-9]{0,5}", count)))
        or (
            days
            and (
                len(days) > 7
                or set(days) - set(weekdays)
                or weekdays[start.day.weekday()] not in days
            )
        )
    ):
        raise CalendarGap(UNSUPPORTED)
    if until:
        limit = stamp(
            until, {} if isinstance(start.value, datetime) else {"VALUE": "DATE"}
        )
        earliest = start.utc() if start.zone else start.value
        if limit.zone != ("UTC" if start.zone else "") or limit.value < earliest:
            raise CalendarGap("The recurrence end does not match the start.")
        until = limit.value
    return (
        int(interval),
        {weekdays.index(day) for day in days},
        int(count) if count else None,
        until,
    )


def _repeats(start, rule, days):
    interval, weekdays, count, until = _pattern(rule, start)
    # COUNT includes valid earlier starts, even those removed by EXDATE. Bound
    # the lookback independently of the dates chosen for the preview.
    if count:
        span = (max(days) - start.day).days
        if span > 3660:
            raise CalendarGap(
                "Counting earlier starts would exceed the ten-year review limit."
            )
        candidates = (start.day + timedelta(days=i) for i in range(span + 1))
    else:
        candidates = sorted(days)
    for day in candidates:
        distance = (day - start.day).days
        if distance < 0:
            continue
        if weekdays:
            if (
                day.weekday() not in weekdays
                or (distance + start.day.weekday()) // 7 % interval
            ):
                continue
        elif distance % interval:
            continue
        point = start.on(day)
        instant = point.utc() if point.zone else point.value
        if instant is None:
            continue
        if until and instant > until:
            break
        if day in days:
            yield point
        if count:
            count -= 1
            if not count:
                break


def starts(master, changes, window):
    """Keep both sides of a move reachable, even across window boundaries."""
    first, last = map(date.fromisoformat, window)
    if not 0 <= (last - first).days < MAX_DAYS:
        raise CalendarGap(f"Choose 1 to {MAX_DAYS} days.")
    start = master.start
    if master.cancelled:
        return []
    days = {first + timedelta(days=i) for i in range((last - first).days + 1)}
    # Validate every supplied exception before applying the display window.
    days.update(original.day for original in changes)
    rule = master.one("RRULE")
    if rule:
        if rule.params:
            raise CalendarGap(UNSUPPORTED)
        slots = dict.fromkeys(_repeats(start, rule.value, days), rule)
    else:
        slots = {}
    if start.day in days:
        slots[start] = master.one("DTSTART")
    excluded = {}
    for field in master.fields:
        if field.name not in {"EXDATE", "RDATE"}:
            continue
        for value in field.value.split(","):
            point = stamp(value, field.params)
            if point.clock != start.clock:
                raise CalendarGap(
                    "An exception uses a different clock from the series."
                )
            if point.day in days:
                (slots if field.name == "RDATE" else excluded).setdefault(point, field)
    for original in changes:
        if original not in slots or original in excluded:
            raise CalendarGap(
                "A changed instance could not be matched to one scheduled start."
            )
    result = []
    for original, field in slots.items():
        change = changes.get(original)
        when = original
        kind = "Scheduled"
        if change:
            if change.cancelled:
                field = change.one("STATUS") or change.one("METHOD")
                kind = "Cancelled"
            else:
                field = change.one("DTSTART")
                when = change.start
                kind = "Moved" if when != original else "Updated"
        elif original in excluded:
            field = excluded[original]
            kind = "Excluded"
        elif field.name == "RDATE":
            kind = "Added"
        version = change or master
        if kind == "Scheduled" and version.value("STATUS").upper() == "TENTATIVE":
            kind = "Tentative"
        if first <= original.day <= last or first <= when.day <= last:
            result.append(
                {
                    "day": when.day.isoformat(),
                    "when": when.label(),
                    "original": original.label() if original != when else "",
                    "kind": kind,
                    "line": field.line,
                    "component": version.line,
                    "original_line": change.one("RECURRENCE-ID").line
                    if change
                    else None,
                    "title": version.title or master.title,
                }
            )
            if len(result) > MAX_STARTS:
                raise CalendarGap("More than 256 starts. Choose a shorter date range.")
    return result
