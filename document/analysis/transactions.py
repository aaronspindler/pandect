"""Interpret reported statement rows within one bounded native extraction."""

import re
from collections import defaultdict
from datetime import date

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
        "amount": amount if re.fullmatch(r"[+-]?\d{1,12}\.\d{2}", amount) else None,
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


def _compare(current, previous, reason):
    """Give both sides a direct comparison, without expanding repeated pairs."""
    for (_, entry), (other_item, other) in ((current, previous), (previous, current)):
        entry.setdefault("comparisons", {}).setdefault(
            reason,
            {"item": other_item, "line": other["line"], "object": other["line_object"]},
        )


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
    references, occurrences = {}, {}
    for number, item in pages:
        layout = item["statement"]
        entries = [_entry(row, layout["unit"]) for row in layout["rows"]]
        item["transactions"] = {
            "version": "1",
            "duplicate_document": len(originals[item["values"]["Input SHA-256"]]) > 1,
            "entries": entries,
        }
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
    return None
