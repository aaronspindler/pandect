"""A transient, offline view of UTF-8 iCalendar originals in the parser child."""

import re
from collections import defaultdict
from dataclasses import dataclass, field

from document.calendar_starts import (
    MAX_STARTS,
    CalendarGap,
    Stamp,
    stamp,
    starts,
)

MAX_CALENDAR_BYTES = 128 * 1024
MAX_LINES = 2048
MAX_LINE = 4096
MAX_EVENTS = 64

LABELS = {
    "METHOD": "Method",
    "UID": "Invitation ID",
    "SEQUENCE": "Sequence",
    "DTSTAMP": "Version timestamp",
    "SUMMARY": "Summary",
    "RECURRENCE-ID": "Original start",
    "DTSTART": "Start",
    "DTEND": "End (exclusive)",
    "DURATION": "Duration",
    "RRULE": "Repeat rule",
    "RDATE": "Additional starts",
    "EXDATE": "Excluded starts",
    "LOCATION": "Location",
    "ORGANIZER": "Organizer",
    "ATTENDEE": "Participant",
    "STATUS": "Status",
}
TEXT_ESCAPES = {"n": "\n", "N": "\n", "\\": "\\", ";": ";", ",": ","}


@dataclass
class Property:
    line: int = field(compare=False)
    name: str
    params: dict
    value: str

    def display(self):
        if self.name in {"DTSTART", "DTEND", "RECURRENCE-ID", "DTSTAMP"}:
            try:
                return stamp(self.value, self.params).label()
            except ValueError, OverflowError:
                return self.value
        if self.name == "ATTENDEE":
            reply = self.params.get("PARTSTAT", "No reply status supplied")
            return f"{self.value} · {reply}"
        if self.name in {"SUMMARY", "LOCATION"}:
            return re.sub(r"\\([nN\\;,])", lambda m: TEXT_ESCAPES[m[1]], self.value)
        return self.value


def _property(line, text):
    # Only a colon outside a quoted parameter separates the value. Keep
    # addresses, links and attachment data as inert text.
    match = re.fullmatch(
        r'([A-Za-z0-9-]+)((?:;[A-Za-z0-9-]+=(?:"[^"]*"|[^":;]+))*):(.*)', text
    )
    if not match:
        raise CalendarGap(f"Could not read the property on line {line}.")
    params = {}
    for key, val in re.findall(r';([A-Za-z0-9-]+)=("[^"]*"|[^":;]+)', match[2]):
        if key.upper() in params:
            raise CalendarGap(f"Repeated parameter on line {line}.")
        params[key.upper()] = val.strip('"')
    return Property(line, match[1].upper(), params, match[3])


def _lines(text):
    if len(text.encode()) > MAX_CALENDAR_BYTES:
        raise CalendarGap("Calendar review supports files up to 128 KiB.")
    lines = []
    for i, text_line in enumerate(re.split(r"\r\n?|\n", text), 1):
        if i > MAX_LINES:
            raise CalendarGap("Calendar review supports up to 2,048 lines.")
        if lines and text_line.startswith((" ", "\t")):
            lines[-1]["text"] += "\n" + text_line
        else:
            lines.append({"line": i, "text": text_line})
        if len(lines[-1]["text"]) > MAX_LINE:
            raise CalendarGap("A folded property exceeds 4,096 characters.")
    return lines


@dataclass
class Event:
    line: int
    fields: list[Property] = field(default_factory=list)
    sequence: int | None = None
    start: Stamp | None = None
    original: Stamp | None = None
    verdict: str = ""
    kind: str = "Source only"
    title: str = ""

    def one(self, name):
        return next((p for p in self.fields if p.name == name), None)

    def value(self, name):
        prop = self.one(name)
        return prop.value if prop else ""

    @property
    def cancelled(self):
        return self.kind == "Cancelled"

    def read(self):
        method = self.value("METHOD").upper()
        if method == "REPLY":
            # Participant data never decides the schedule, even if malformed.
            self.kind = "Reply"
        for name in LABELS:
            if name in {"ATTENDEE", "RDATE", "EXDATE"}:
                continue
            if sum(p.name == name for p in self.fields) > 1:
                raise CalendarGap(f"Repeated {name} in the event at line {self.line}.")
        if not self.value("UID").strip():
            raise CalendarGap(f"Missing invitation ID at line {self.line}.")
        if prop := self.one("SEQUENCE"):
            if (
                not re.fullmatch("[0-9]{1,10}", prop.value)
                or int(prop.value) > 2147483647
            ):
                raise CalendarGap(f"Invalid sequence at line {prop.line}.")
            self.sequence = int(prop.value)
        else:
            self.sequence = 0
        if prop := self.one("SUMMARY"):
            title = prop.display()
            self.title = title[:159] + "…" if len(title) > 160 else title
        if method not in {"", "PUBLISH", "REQUEST", "CANCEL", "REPLY"}:
            raise CalendarGap("An invitation method is unsupported.")
        if self.one("EXRULE"):
            raise CalendarGap("An exclusion rule is unsupported.")
        status = self.value("STATUS").upper()
        if status not in {"", "CONFIRMED", "TENTATIVE", "CANCELLED"} or (
            method == "CANCEL" and status not in {"", "CANCELLED"}
        ):
            raise CalendarGap("An event status is unsupported or contradictory.")
        if prop := self.one("DTSTART"):
            self.start = stamp(prop.value, prop.params)
        if prop := self.one("RECURRENCE-ID"):
            self.original = stamp(prop.value, prop.params)
            if self.start and (
                type(self.start.value) is not type(self.original.value)
                or bool(self.start.zone) != bool(self.original.zone)
            ):
                raise CalendarGap("A moved start changes clock precision.")
        if prop := self.one("DTEND"):
            end = stamp(prop.value, prop.params)
            if self.one("DURATION") or not self.start or not self.start.before(end):
                raise CalendarGap("The end of an event is ambiguous or out of order.")
        if method == "REPLY":
            return
        if method == "CANCEL" or status == "CANCELLED":
            self.kind = "Cancelled"
        elif not self.start:
            raise CalendarGap(f"Missing event start at line {self.line}.")
        elif self.original and self.original != self.start:
            self.kind = "Moved"
        elif self.original or self.sequence:
            self.kind = "Update"
        else:
            self.kind = "Invitation"

    def record(self):
        when = self.original if self.cancelled else self.start or self.original
        return {
            "line": self.line,
            "title": self.title,
            "sequence": self.sequence,
            "kind": self.kind,
            "verdict": self.verdict,
            "when": when.label() if when else "",
            "fields": [
                {
                    "name": p.name,
                    "label": LABELS[p.name],
                    "line": p.line,
                    "value": p.display(),
                }
                for p in self.fields
                if p.name in LABELS
            ],
        }


def _events(lines, notes):
    stack = []
    events = []
    for row in lines:
        line = row["line"]
        if not row["text"]:
            continue
        prop = _property(line, re.sub(r"\n[ \t]", "", row["text"]))
        name = prop.name
        value = prop.value.upper()
        if name == "BEGIN":
            if not stack and value == "VCALENDAR":
                header = {}
                batch = []
            elif stack == ["VCALENDAR"] and value == "VEVENT":
                if len(events) + len(batch) >= MAX_EVENTS:
                    raise CalendarGap("Calendar review supports up to 64 events.")
                batch.append(Event(line))
            elif not stack or value in {"VCALENDAR", "VEVENT"} or len(stack) >= 4:
                raise CalendarGap(f"Unexpected component at line {line}.")
            elif value == "VTIMEZONE":
                notes.add("Embedded time zone definitions appear only in the source.")
            elif len(stack) == 1:
                notes.add("Non-event components appear only in the source.")
            stack.append(value)
        if stack == ["VCALENDAR", "VEVENT"]:
            row["component"] = batch[-1].line
        if name == "END":
            if not stack or stack.pop() != value:
                raise CalendarGap(f"Unexpected component end at line {line}.")
            if not stack:
                if (
                    "VERSION" not in header
                    or header["VERSION"].value != "2.0"
                    or (
                        "CALSCALE" in header
                        and header["CALSCALE"].value.upper() != "GREGORIAN"
                    )
                ):
                    raise CalendarGap(
                        "Calendar review requires Gregorian iCalendar 2.0."
                    )
                for event in batch:
                    if "METHOD" in header:
                        event.fields.insert(0, header["METHOD"])
                events.extend(batch)
        elif name != "BEGIN":
            if not stack:
                raise CalendarGap(f"Expected a calendar at line {line}.")
            if stack == ["VCALENDAR"] and name in {"VERSION", "METHOD", "CALSCALE"}:
                if name in header:
                    raise CalendarGap(f"Repeated calendar property at line {line}.")
                header[name] = prop
            elif stack == ["VCALENDAR", "VEVENT"]:
                if name == "METHOD":
                    raise CalendarGap(f"Unexpected event method at line {line}.")
                if name == "UID" and batch[-1].one("UID"):
                    raise CalendarGap(f"Repeated invitation ID at line {line}.")
                batch[-1].fields.append(prop)
    if stack:
        raise CalendarGap("The calendar ends before its last component is closed.")
    if not events:
        raise CalendarGap("No event components found.")
    return events


def _versions(events):
    """A reply cannot replace the invitation. Never break a tie by file order."""
    versions = defaultdict(list)
    for event in events:
        if event.kind != "Reply":
            versions[event.original].append(event)
    if len({e.value("ORGANIZER") for e in events if e.kind != "Reply"}) > 1:
        raise CalendarGap("Organizer details differ across versions.")
    if not versions:
        raise CalendarGap("Only participant replies were supplied.")
    current = {}
    conflict = False
    for original, group in versions.items():
        highest = max(e.sequence for e in group)
        for event in group:
            if event.sequence < highest:
                event.verdict = "Earlier version"
            elif original not in current:
                event.verdict = "Latest supplied"
                current[original] = event
            else:
                prior = current[original]
                if prior.fields == event.fields:
                    event.verdict = "Duplicate"
                else:
                    event.verdict = prior.verdict = "Conflicting versions"
                    conflict = True
    if conflict:
        raise CalendarGap("Conflicting updates at the same sequence.")
    master = current.pop(None, None)
    if not master:
        raise CalendarGap("No original series was supplied.")
    if master.cancelled:
        return master, {}
    if any(
        key.clock != master.start.clock
        or e.sequence < master.sequence
        or any(e.one(name) for name in ("RRULE", "RDATE", "EXDATE"))
        for key, e in current.items()
    ):
        raise CalendarGap("A change cannot be reconciled with the latest series.")
    return master, current


def _omission(line, error, *, reply=False):
    reason = (
        str(error) if isinstance(error, CalendarGap) else "A date or time is invalid."
    )
    action = "Reply details incomplete" if reply else "Starts withheld"
    return f"Line {line} · {action}. {reason}"


def inspect_calendar(text, window):
    notes = set()
    try:
        lines = _lines(text)
        events = _events(lines, notes)
    except CalendarGap as problem:
        return {"error": str(problem)}
    groups = defaultdict(list)
    for event in events:
        groups[event.value("UID")].append(event)
    records = []
    occurrences = []
    for group in groups.values():
        invalid = False
        for event in group:
            try:
                event.read()
            except (ValueError, OverflowError) as error:
                reply = event.kind == "Reply"
                notes.add(_omission(event.line, error, reply=reply))
                if not reply:
                    invalid = True
        if not invalid:
            source_line = group[0].line
            group.sort(key=lambda e: (e.sequence is None, e.sequence))
            try:
                master, changes = _versions(group)
                if window:
                    selected = starts(master, changes, window)
                    if len(occurrences) + len(selected) > MAX_STARTS:
                        raise CalendarGap(
                            "More than 256 starts. Choose a shorter date range."
                        )
                    occurrences.extend(selected)
            except (ValueError, OverflowError) as error:
                notes.add(_omission(source_line, error))
        records.extend(e.record() for e in group)
    return {
        "events": records,
        "lines": lines,
        "notes": sorted(notes),
        "starts": sorted(occurrences, key=lambda item: (item["day"], item["when"])),
    }
