"""Compare dated sender assertions, never identities or travel completion."""

from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime, timedelta
from time import monotonic

from django.conf import settings
from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.parser_contract import MAX_BYTES
from core.parsers import preview_slot, read_source, run_parser
from core.storage import verify_file_contents
from core.usage_budget import reserve_request
from document.email_parser import is_email_filename
from document.travel_parser import LABELS, LEG, STATUSES, scheduled

MAX_EMAILS = 8
SELECTION = f"Choose 2–{MAX_EMAILS} original .eml documents."


def validate_selection(sources):
    if not 2 <= len(sources) <= MAX_EMAILS or any(
        source.kind != "document"
        or source.derived_result_id
        or source.attachment
        or not is_email_filename(source.item.original_filename)
        for source in sources
    ):
        raise ValidationError(SELECTION)
    if sum(s.item.byte_size for s in sources) > min(
        MAX_BYTES, settings.PANDECT_ANALYSIS_MAX_BYTES
    ):
        raise ValidationError(
            "Use up to 16 MiB in total, subject to the installation limit.",
            code="source_material_limit",
        )


def verify_originals(sources, *, actor_id=None):
    """One deadline per selection. Interactive checks also share a preview slot."""
    case_id = sources[0].item.case_id
    if actor_id is not None and not reserve_request(
        "itinerary-checks",
        actor_id,
        case_id,
        installation_limit=144,
        account_limit=36,
        case_limit=72,
        window=timedelta(minutes=1),
    ):
        raise AnalysisError("original_review_rate_limit")
    with preview_slot(actor_id, case_id) if actor_id is not None else nullcontext():
        deadline = monotonic() + (5 if actor_id is not None else 45)
        for source in sources:
            verify_file_contents(source.item, case_id, deadline=deadline)


def _identity(record):
    values = record["values"]
    return tuple(values.get(k) for k in ("booking", "traveler", "airline"))


def read_message(raw):
    try:
        return run_parser("travel_history", raw)
    except AnalysisError as error:
        if error.code not in {
            "malformed_input",
            "email_header_limit",
            "email_structure_limit",
            "extracted_text_limit",
        }:
            raise
        return {
            "fields": {},
            "order": None,
            "notes": ["Malformed email or reader limit exceeded."],
            "supported": False,
        }


def _record(source, message):
    parsed = message | {"notes": list(message["notes"])}
    values = {
        key: cell["value"] for key, cell in parsed["fields"].items() if "value" in cell
    }
    leg = LEG.fullmatch(values.get("leg", ""))
    numbers = tuple(map(int, leg.groups())) if leg else ()
    if parsed["supported"]:
        if not numbers or numbers[0] > numbers[1]:
            numbers = ()
            parsed["notes"].append("Missing or invalid leg number.")
        if values.get("status") not in STATUSES:
            parsed["notes"].append("Unknown flight status. Check the wording.")
        for key in ("departure", "arrival"):
            if values.get(key) and not scheduled(values[key]):
                parsed["notes"].append(
                    f"{LABELS[key]} has no supported time with an offset."
                )
        if any(cell.get("conflict") for cell in parsed["fields"].values()):
            parsed["notes"].append("Conflicting markup. Compare both versions.")
    return parsed | {
        "source": source,
        "values": values,
        "leg": numbers,
        "date": datetime.fromisoformat(parsed["order"]) if parsed["order"] else None,
    }


def _changes(before, after):
    result = []
    for key in ("departure", "arrival", "flight", "origin", "destination", "status"):
        a, b = before.get(key), after.get(key)
        if not a or not b or a == b:
            continue
        if key in ("departure", "arrival"):
            if not scheduled(a) or not scheduled(b):
                result.append(
                    f"{LABELS[key]} wording differs. Timing remains unresolved."
                )
                continue
            if scheduled(a) == scheduled(b):
                result.append(
                    f"{LABELS[key]} uses another offset or format for the same instant."
                )
                continue
        result.append(f"{LABELS[key]} changed.")
    if not result:
        if all(before.get(k) and after.get(k) for k in ("departure", "arrival")):
            result.append("Departure and arrival wording matches the earlier message.")
        else:
            result.append("Incomplete schedule. Check both messages.")
    return result


def _compare_group(records, ordered):
    if not all(_identity(records[0])):
        for record in records:
            record["notes"].append(
                "Incomplete booking, traveler or airline. Review separately."
            )
        return
    legs = [record["leg"] for record in records if record["leg"]]
    totals = {total for _, total in legs}
    if len(totals) > 1:
        for record in records:
            record["notes"].append(
                "Leg counts disagree. Review each version separately."
            )
        return
    if totals:
        missing = set(range(1, totals.pop() + 1)) - {number for number, _ in legs}
        for number in sorted(missing):
            records[0]["notes"].append(f"Missing leg {number} in this selection.")
    previous = {}
    for record in records:
        leg = record["leg"]
        if not leg or not ordered:
            continue
        if leg in previous:
            record["changes"] = _changes(previous[leg], record["values"])
        previous[leg] = record["values"]


def _item(record):
    source, fields = record["source"], record["fields"]
    status = record["values"].get("status")
    title = f"{status} itinerary" if status in STATUSES else "Itinerary for review"
    anchors = [
        source.anchor(field=key, **fields[key]) for key in LABELS if key in fields
    ]
    return {
        "label": title if record["supported"] else "Unsupported flight email",
        "text": " ".join(record.get("changes", [])),
        "values": {"Coverage": " ".join(record["notes"])} if record["notes"] else {},
        "source_ids": [source.id],
        "anchors": anchors or [source.anchor()],
        "report_only": True,
    }


def compare(sources, parameters, *, report_progress):
    validate_selection(sources)
    messages = []
    for i, source in enumerate(sources, 1):
        raw, _ = read_source(source)
        messages.append(read_message(raw))
        report_progress(i * 95 // len(sources))
    return build_report(sources, messages)


def build_report(sources, messages):
    records = [
        _record(source, message)
        for source, message in zip(sources, messages, strict=True)
    ]
    dates = [record["date"] for record in records]
    ordered = all(dates) and len(set(dates)) == len(records)
    if ordered:
        records.sort(key=lambda r: r["date"])
    groups = defaultdict(list)
    identities = defaultdict(set)
    for record in records:
        if not record["supported"]:
            continue
        identity = _identity(record)
        groups[identity].append(record)
        if identity[0]:
            identities[identity[0]].add(identity[1:])
    for identity, group in groups.items():
        if len(identities[identity[0]]) > 1:
            for record in group:
                record["notes"].append(
                    "Shared reference with different traveler or airline details. "
                    "Review separately."
                )
        else:
            _compare_group(group, ordered)
    order = (
        "Shown by reported message date."
        if ordered
        else ("Message order unresolved. Check missing, ambiguous or tied dates.")
    )
    summary = (
        f"{order} Review traveler names before linking anyone. "
        "An itinerary alone cannot establish payment, boarding or arrival."
    )
    outcome = "complete"
    if not groups:
        outcome = "unsupported"
    elif not ordered or any(record["notes"] for record in records):
        outcome = "partial"
    return output(
        summary,
        items=[_item(record) for record in records],
        outcome=outcome,
        warnings=[
            "Changes compare the same numbered leg, reference, airline and traveler. "
            "The sender and dates are unverified. No person has been linked."
        ],
    )
