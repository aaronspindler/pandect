"""Compare two supplied listings without inferring event identity or attendance."""

from datetime import UTC, datetime

from django.utils.formats import date_format
from django.utils.timezone import localtime

from core.analysis.presentation import measurement_timestamp
from core.analysis.sources import output
from core.parsers import run_parser
from socialmedia.captures import for_original
from socialmedia.event_parser import FIELDS, SCHEMAS

SIDES = ("Notice A", "Notice B")
TIMES = {"published": "Publication", "collected": "Collection"}
STATUSES = {
    "EventScheduled": "scheduled",
    "EventMovedOnline": "moved online",
    "EventCancelled": "cancelled",
    "EventPostponed": "postponed",
    "EventRescheduled": "rescheduled",
}


def capture_snapshot(capture):
    def stamp(value):
        return value.astimezone(UTC).isoformat() if value else None

    return {
        "id": str(capture.pk),
        "published": stamp(capture.published_at),
        "collected": stamp(capture.collected_at),
    }


def notice_capture(case, text_id):
    capture = for_original(case, "text", text_id)
    return capture_snapshot(capture) if capture else None


def _same_start(left, right):
    """Compare only dates with dates, and timestamps with the same zone precision."""
    if ("T" in left) != ("T" in right):
        return None
    a, b = datetime.fromisoformat(left), datetime.fromisoformat(right)
    if (a.tzinfo is None) != (b.tzinfo is None):
        return None
    return a == b


def _start_change(earlier, later, rescheduled):
    start, new = earlier.get("startDate"), later.get("startDate")
    previous = later.get("previousStartDate")
    if previous and start and _same_start(previous, start) is not True:
        return "The previous start cannot be matched. The change remains unresolved."
    if start and new:
        same = _same_start(start, new)
        if same is None:
            return (
                "The start times have different precision or zone information. "
                "The change remains unresolved."
            )
        if not same:
            return "The reported start changed."
        if start != new and datetime.fromisoformat(start).tzinfo:
            return "Both starts describe the same instant."
    return "A replacement start remains unresolved." if rescheduled else ""


def _summary(records, times):
    if not all(records):
        return "The schedule remains unresolved. Check the original notices."
    first, second = records
    if first == second:
        return (
            "The supported fields repeat the same listing. A syndicated copy "
            "does not independently confirm it."
        )
    if any(
        first.get(k) and second.get(k) and first[k] != second[k]
        for k in ("@id", "name", "organizer")
    ):
        return (
            "The notices may concern different events. Differences remain unresolved."
        )
    a, b = (info["published"] for info in times)
    if (
        not a
        or not b
        or a == b
        or any(
            datetime.fromisoformat(info["published"])
            > datetime.fromisoformat(info["collected"])
            for info in times
        )
    ):
        return (
            "Publication order is unclear. Differences remain unresolved. "
            "Collection order cannot establish which notice came later."
        )
    if datetime.fromisoformat(a) < datetime.fromisoformat(b):
        order, earlier, later = "A was published before B.", first, second
    else:
        order, earlier, later = "B was published before A.", second, first

    changes = []
    status = later.get("eventStatus", "")
    if status.startswith(tuple(base + "/" for base in SCHEMAS)):
        status = status.split("/", 3)[3]
    if status in STATUSES:
        changes.append(f"The later listing marks the event as {STATUSES[status]}.")
    if status == "EventPostponed":
        changes.append("No replacement date is established by postponement.")
    elif status == "EventCancelled":
        changes.append("Any listed time may describe the cancelled plan.")
    elif change := _start_change(earlier, later, status == "EventRescheduled"):
        changes.append(change)
    if (
        earlier.get("location")
        and later.get("location")
        and earlier["location"] != later["location"]
    ):
        changes.append("The venue wording changed.")
    return " ".join([order, *changes])


def read_notice(text):
    return run_parser("event_notices", text.encode())


def compare(sources, parameters, *, times):
    return build_report(
        sources, [read_notice(source.text) for source in sources], times
    )


def build_report(sources, parsed, times):
    records = [
        {key: cell["value"] for key, cell in result.get("fields", {}).items()}
        for result in parsed
    ]
    warnings = [
        f"{side} · {result['unsupported']}"
        for side, result in zip(SIDES, parsed, strict=True)
        if "unsupported" in result
    ]
    warnings.append(
        "Check that both listings refer to the same event. "
        "Reported times keep their original wording and offsets."
    )
    items = []
    for key, label in (TIMES | FIELDS).items():
        if (
            key not in TIMES
            and key not in ("startDate", "eventStatus")
            and not any(key in record for record in records)
        ):
            continue
        values, anchors = {}, []
        for side, source, result, stamp in zip(
            SIDES, sources, parsed, times, strict=True
        ):
            if key in TIMES:
                values[side] = stamp[key] or "Not recorded"
                anchors.append(source.anchor(capture_field=key))
            elif cell := result.get("fields", {}).get(key):
                values[side] = cell["value"]
                anchors.append(source.anchor(start=cell["start"], end=cell["end"]))
            else:
                values[side] = (
                    "Unsupported notice" if "unsupported" in result else "Not supplied"
                )
                anchors.append(source.anchor())
        items.append(
            {
                "label": label,
                "values": values,
                "source_ids": [s.id for s in sources],
                "anchors": anchors,
                "report_only": True,
            }
        )
    return output(
        _summary(records, times)
        + " A listing alone cannot establish a booking or attendance.",
        items=items,
        warnings=warnings,
        outcome="complete"
        if all(records)
        else "partial"
        if any(records)
        else "unsupported",
    )


def present(operation, items, formatter):
    """Localize intake dates and preserve event literals beside their citations."""
    for item in items:
        item["comparison_sources"] = item["sources"]
        item["measurements"] = []
        for side, source in zip(SIDES, item["sources"], strict=False):
            source["label"] = f"{side} · {source['label']}"
            value = item.get("values", {}).get(side, "")
            if item["label"] in TIMES.values() and (
                stamp := measurement_timestamp("captured_at", value)
            ):
                value = date_format(localtime(stamp), "j M Y, H:i:s T")
            source["excerpt"] = value
    return [{"items": items}]
