"""Interpret reported statement rows within one bounded native extraction."""

import re
from collections import defaultdict
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal
from time import monotonic

from core.analysis.errors import AnalysisError
from core.parser_contract import MAX_BYTES
from document.statement import ORDER_TITLE

DEBITS = {"Purchase", "Posted replacement", "Recurring charge"}
CREDITS = {"Refund", "Partial refund"}
CONTEXT = {
    "Balance": "Balance only",
    "Balance carried forward": "Balance only",
    "Opening balance": "Balance only",
    "Closing balance": "Balance only",
    "Subtotal": "Subtotal only",
    "Total": "Total only",
    "Transfer": "Check both sides of the transfer",
    "Invoice": "Payment unconfirmed",
}
MAX_ROWS = 1000
MAX_ORDER_DOCUMENTS = 8
VERIFICATION_SECONDS = 5
AMOUNT = re.compile(r"[+-]?\d{1,12}\.\d{2}")
ORDER_CHARGES = {"Purchase", "Renewal", "Bundle"}
ORDER_CONTEXT = {
    "Installation": "Installation record only",
    "Included item": "Included in a bill",
}


def _date(value):
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return None


def _label(value):
    return None if value.casefold() in {"", "?", "-", "unknown", "n/a"} else value


def _entry(row, unit):
    line, posted, authorized, reference, party, kind, amount = (
        cell["text"] if cell else "" for cell in row
    )
    issues = []
    entry = {
        "line": line,
        "line_object": row[0]["object"],
        "posted": _date(posted),
        "authorized": _date(authorized),
        "reference": _label(reference),
        "party": _label(party),
        "kind": kind if kind in DEBITS | CREDITS | CONTEXT.keys() else None,
        "amount": amount if AMOUNT.fullmatch(amount) else None,
        "currency": unit,
        "issues": issues,
    }
    if not entry["amount"]:
        issues.append("Unclear amount")
    elif (kind in DEBITS and not amount.startswith("-")) or (
        kind in CREDITS and not amount.startswith("+")
    ):
        issues.append("Check amount sign")
    if not unit:
        issues.append("Unknown currency")
    if kind in CONTEXT:
        entry["context"] = CONTEXT[kind]
    if kind not in CONTEXT or kind in {"Invoice", "Transfer"}:
        if not entry["kind"]:
            issues.append("Unclear kind")
        if not entry["posted"]:
            issues.append("Unclear posting date")
        if authorized and not entry["authorized"]:
            issues.append("Unclear authorization date")
        elif entry["posted"] and (entry["authorized"] or "") > entry["posted"]:
            issues.append("Authorization after posting")
        if not entry["reference"]:
            issues.append("Unknown reference")
        if not entry["party"]:
            issues.append("Unknown party")
    return entry


def _order_entry(row, unit):
    line, day, period, order, product, event, amount = (
        cell["text"] if cell else "" for cell in row
    )
    issues = []
    bill = re.fullmatch(r"Bundle of ([1-9][0-9]{0,2})", event)
    kind = "Bundle" if bill else event
    entry = {
        "line": line,
        "line_object": row[0]["object"],
        "date": _date(day),
        "period": None,
        "reference": _label(order),
        "product": _label(product),
        "kind": kind
        if bill or event in ("Purchase", "Renewal", "Refund", *ORDER_CONTEXT)
        else None,
        "currency": unit,
        "amount": amount if AMOUNT.fullmatch(amount) else None,
        "issues": issues,
    }
    if period:
        start, _, end = period.partition("/")
        if _date(start) and _date(end) and start <= end:
            entry["period"] = [start, end]
        else:
            issues.append("Unclear service period")
    elif event == "Renewal":
        issues.append("Renewal period missing")
    if not entry["date"]:
        issues.append("Unclear order date")
    if not entry["kind"]:
        issues.append("Unclear event")
    if not entry["reference"] or "*" in order or "?" in order:
        entry["reference"] = None
        issues.append("Unclear order reference")
    if bill:
        entry["expected_items"] = int(bill[1])
    elif not entry["product"]:
        issues.append("Unknown product")
    if kind in ORDER_CONTEXT:
        entry["context"] = ORDER_CONTEXT[kind]
    if kind == "Installation":
        if amount:
            issues.append("Check amount on installation record")
    elif not entry["amount"]:
        issues.append("Unclear amount")
    elif (kind in ORDER_CHARGES and not amount.startswith("-")) or (
        kind == "Refund" and not amount.startswith("+")
    ):
        issues.append("Check amount sign")
    if not unit:
        issues.append("Unknown currency")
    return entry


def _order_entries(layout):
    entries = [_order_entry(row, layout["unit"]) for row in layout["rows"]]
    groups = defaultdict(list)
    for entry in entries:
        if entry["kind"] in {"Bundle", "Included item"}:
            groups[entry["reference"], entry["date"]].append(entry)
    for (order, day), group in groups.items():
        bills = [e for e in group if e["kind"] == "Bundle"]
        parts = [e for e in group if e["kind"] == "Included item"]
        if not order or not day or len(bills) != 1:
            for e in group:
                e["issues"].append("No unique bill on this page")
            continue
        bill = bills[0]
        expected = bill["expected_items"]
        if len(parts) != expected:
            bill["issues"].append(
                f"{len(parts)} of {expected} items listed. Check the bill."
            )
        if len({part["product"] for part in parts if part["product"]}) != len(parts):
            bill["issues"].append("Repeated or unclear bundle items")
    return entries


def _compare(current, previous, reason):
    """Give both sides a direct comparison, without expanding repeated pairs."""
    for (_, entry), (other_item, other) in ((current, previous), (previous, current)):
        entry.setdefault("comparisons", {}).setdefault(
            reason,
            {"item": other_item, "line": other["line"], "object": other["line_object"]},
        )


def has_order_history(items):
    return any(
        (item.get("statement") or {}).get("heading", {}).get("text") == ORDER_TITLE
        or item.get("transactions", {}).get("version") == "2"
        for item in items
    )


def check_order_limits(sources):
    if (
        len(sources) > MAX_ORDER_DOCUMENTS
        or sum(source.item.byte_size for source in sources) > MAX_BYTES
    ):
        raise AnalysisError("order_review_limit")


def verify_order_originals(sources, data, *, actor_id=None):
    """Bound interactive rechecks together, never cache an integrity decision."""
    from core.parsers import preview_slot
    from core.storage import verify_file_contents
    from core.usage_budget import reserve_request

    items = data.get("items", ())
    if not has_order_history(items):
        return
    check_order_limits(sources)
    case_id = sources[0].item.case_id
    if actor_id is not None and not reserve_request(
        "app-orders",
        actor_id,
        case_id,
        installation_limit=144,
        account_limit=36,
        case_limit=72,
        window=timedelta(minutes=1),
    ):
        raise AnalysisError("order_review_rate_limit")
    selected = {item["source_ids"][0] for item in items if item.get("statement")}
    with preview_slot(actor_id, case_id) if actor_id is not None else nullcontext():
        deadline = monotonic() + VERIFICATION_SECONDS if actor_id is not None else None
        for source in sources:
            if source.id in selected:
                verify_file_contents(source.item, case_id, deadline=deadline)


def _compare_payments(pages):
    """Flag one-to-one candidates only. Never add, deduplicate or assign a payer."""
    orders, charges = defaultdict(list), defaultdict(list)
    for number, item in pages:
        store = item["statement"]["heading"]["text"] == ORDER_TITLE
        for entry in item["transactions"]["entries"]:
            if "context" in entry or not entry["kind"]:
                continue
            reference, amount, unit = (
                entry["reference"],
                entry["amount"],
                entry["currency"],
            )
            day = entry["date"] if store else entry["authorized"] or entry["posted"]
            if not (reference and amount and unit and day) or Decimal(amount).is_zero():
                continue
            if store:
                if not amount.startswith("+" if entry["kind"] == "Refund" else "-"):
                    continue
            elif entry["issues"]:
                continue
            index = orders if store else charges
            index[reference, amount, unit, day].append((number, entry))
    for key in orders.keys() & charges.keys():
        left, right = orders[key], charges[key]
        if len(left) == len(right) == 1:
            reason = (
                "Possible same refund"
                if left[0][1]["kind"] == "Refund"
                else "Possible same payment"
            )
            _compare(left[0], right[0], reason)
        else:
            for _, entry in (*left, *right):
                entry["issues"].append("Multiple possible payment matches")


def add_transactions(items):
    """Save a versioned interpretation beside the exact page and its cell anchors."""
    pages = [(i, item) for i, item in enumerate(items, 1) if item.get("statement")]
    if not pages:
        return None
    if sum(len(item["statement"]["rows"]) for _, item in pages) > MAX_ROWS:
        return (
            f"More than {MAX_ROWS:,} statement rows. Transaction checks skipped. "
            "Review the original statements."
        )
    originals = defaultdict(set)
    for item in items:
        if item["values"].get("Decoded format") == "PDF":
            originals[item["values"]["Input SHA-256"]].add(item["source_ids"][0])
    has_orders = has_order_history(items)
    references, occurrences = {}, {}
    for number, item in pages:
        layout = item["statement"]
        store = layout["heading"]["text"] == ORDER_TITLE
        entries = (
            _order_entries(layout)
            if store
            else [_entry(row, layout["unit"]) for row in layout["rows"]]
        )
        item["transactions"] = {
            "version": "2" if has_orders else "1",
            "duplicate_document": len(originals[item["values"]["Input SHA-256"]]) > 1,
            "entries": entries,
        }
        if store:
            if any(entry["issues"] for entry in entries):
                item["transactions"]["incomplete_orders"] = True
            continue
        account = next(
            (
                _label(field["value"]["text"])
                for field in layout["fields"]
                if field["label"]["text"] == "Account:" and field["value"]
            ),
            None,
        )
        scope = ("account", account) if account else ("source", item["source_ids"][0])
        for row, entry in zip(layout["rows"], entries, strict=True):
            if "context" in entry or not entry["reference"]:
                continue
            current = (number, entry)
            # Compare literals, never collapse two different unknowns to one value.
            signature = (
                scope,
                layout["columns"][-1]["text"],
                *(c["text"] if c else "" for c in row[1:]),
            )
            if signature in occurrences:
                _compare(current, occurrences[signature], "Possible duplicate")
                continue
            occurrences[signature] = current
            key = (scope, entry["reference"])
            if key not in references:
                references[key] = current
                continue
            previous = references[key][1]
            related = (
                previous["kind"]
                and entry["kind"]
                and previous["kind"] != entry["kind"]
                and all(
                    entry[k] and previous[k] == entry[k] for k in ("party", "currency")
                )
            )
            _compare(
                current,
                references[key],
                "Reconcile shared reference" if related else "Conflicting reference",
            )
    if has_orders:
        _compare_payments(pages)
    return None
