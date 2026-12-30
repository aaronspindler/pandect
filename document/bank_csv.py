"""Transient review of one supplied bank CSV profile in the isolated child."""

import csv
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import NamedTuple


class Record(NamedTuple):
    account: str
    authorized: str
    posted: str
    reference: str
    description: str
    kind: str
    amount: str
    currency: str


COLUMNS = tuple(key.title() for key in Record._fields)
HEADER = ",".join(COLUMNS)
LONG_NUMBER = re.compile(r"[0-9](?:[ -]?[0-9]){7,}")
DEBITS = {"Pending", "Posted replacement", "Purchase"}
CREDITS = {"Refund", "Partial refund", "Reversal"}
LIMIT = "Bank preview supports 100 rows and 64 KiB. Review the original CSV."
INVALID = (
    "Bank rows withheld. Check for missing columns, broken quotes or wrapped lines."
)


def _time(value):
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value), "Day"
        if re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?"
            r"(Z|[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00)",
            value,
        ) and not value.endswith("-00:00"):
            precision = "Second" if value[16] == ":" else "Minute"
            return datetime.fromisoformat(value), precision
    except ValueError:
        pass
    return None, ""


def _later(first, second):
    left, left_precision = first
    right, right_precision = second
    # Compare only at the coarser precision. A day has no implied UTC offset.
    if "Day" in (left_precision, right_precision):
        return left.isoformat()[:10] > right.isoformat()[:10]
    if "Minute" in (left_precision, right_precision):
        return left.replace(second=0) > right.replace(second=0)
    return left > right


def _read(line, number):
    fields = next(csv.reader([line], strict=True))
    if len(fields) != len(COLUMNS) or any(
        not s.isprintable() or len(s) > 160 for s in fields
    ):
        raise ValueError
    account, authorized, posted, reference, description, kind, amount, currency = fields
    issues = []
    account_ok = re.fullmatch(r"[0-9]{8,16}", account)
    if not account_ok:
        issues.append("Check account")
    auth = _time(authorized)
    booking = _time(posted)
    if not auth[0] and (authorized or kind == "Pending"):
        issues.append("Check authorization date")
    if (kind == "Pending" and posted) or (kind != "Pending" and not booking[0]):
        issues.append("Check posting date")
    if auth[0] and booking[0] and _later(auth, booking):
        issues.append("Authorization after posting")
    if reference.casefold() == "unknown" or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9-]{0,39}", reference
    ):
        issues.append("Check reference")
    if description.strip().casefold() in {
        "",
        "unknown",
        "?",
        "-",
        "n/a",
    }:
        issues.append("Check description")
    if kind not in DEBITS | CREDITS:
        issues.append("Check kind")
    amount_ok = re.fullmatch(r"[+-]?[0-9]{1,12}\.[0-9]{2}", amount)
    if not amount_ok or not Decimal(amount):
        issues.append("Check amount")
    elif (
        kind in DEBITS
        and not amount.startswith("-")
        or kind in CREDITS
        and not amount.startswith("+")
    ):
        issues.append("Check amount sign")
    if currency != "CAD":
        issues.append("Check currency")

    precision = {"Authorized": auth[1], "Posted": booking[1]}
    cells = _cells(line, fields, account_ok, precision, amount_ok)
    return Record(*fields), {
        "number": number,
        "cells": cells,
        "issues": issues,
        "links": [],
    }


def _cells(line, fields, account_ok, precision, amount_ok):
    # Check exact field boundaries after decoding, including optional quotes.
    cells, literals = [], []
    start = 0
    for heading, value in zip(COLUMNS, fields, strict=True):
        quoted = line.startswith('"', start)
        if not quoted and '"' in value:
            raise ValueError
        literal = '"' + value.replace('"', '""') + '"' if quoted else value
        literals.append(literal)
        start += len(literal) + 1
        if heading == "Account":
            value = literal = "••••" + value[-4:] if account_ok else "Hidden"
        elif not precision.get(heading) and not (heading == "Amount" and amount_ok):
            value = LONG_NUMBER.sub("••••", value)
            literal = LONG_NUMBER.sub("••••", literal)
        cells.append(
            {
                "heading": heading,
                "value": value,
                "source": literal,
                "precision": precision.get(heading, ""),
            }
        )
    if ",".join(literals) != line:
        raise ValueError
    return cells


def _link(first, second, label, reverse):
    first["links"].append((label, second["number"]))
    second["links"].append((reverse, first["number"]))


def _compare(group):
    """Only propose a unique sequence. File order never decides a match."""
    by_kind = {entry.kind: entry for entry in group}
    if len(group) == 1 and by_kind.keys() <= {"Pending", "Purchase"}:
        return
    if len({entry.account for entry in group}) > 1:
        return "Check account"
    pending = by_kind.get("Pending")
    charges = [
        entry for entry in group if entry.kind in {"Purchase", "Posted replacement"}
    ]
    credits = [entry for entry in group if entry.kind in CREDITS]
    conflict = "Review shared or unmatched reference"
    if (
        any(row["issues"] for row in group.values())
        or len(by_kind) != len(group)
        or len(charges) != 1
        or len(credits) > 1
        or len({entry.description for entry in group}) != 1
        or bool(pending) != ("Posted replacement" in by_kind)
    ):
        return conflict
    charge = charges[0]
    if pending and (
        charge.authorized != pending.authorized or charge.amount != pending.amount
    ):
        return conflict
    if credits:
        credit = credits[0]
        paid, returned = -Decimal(charge.amount), Decimal(credit.amount)
        if _later(_time(charge.posted), _time(credit.posted)):
            return "Credit posted before charge"
        # A day-only posting can conceal a conflict between more precise clocks.
        if charge.authorized and any(
            _later(_time(charge.authorized), _time(value))
            for value in (credit.authorized, credit.posted)
            if value
        ):
            return "Credit before charge authorization"
        if credit.kind == "Partial refund":
            if returned >= paid:
                return conflict
        elif returned != paid:
            return conflict
    if pending:
        _link(group[pending], group[charge], "Possible replacement", "Pending")
    if credits:
        _link(group[charge], group[credit], credit.kind, charge.kind)


def bank_preview(text):
    if text != HEADER and not text.startswith((HEADER + "\n", HEADER + "\r")):
        return None
    if len(text.encode()) > 64 * 1024:
        return {"gap": LIMIT}
    # One CSV record per physical line. Unicode separators are not line breaks.
    lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    if lines[0] != HEADER:
        return {"gap": INVALID}
    if len(lines) > 101:
        return {"gap": LIMIT}
    rows, originals, copies = [], {}, []
    references = defaultdict(dict)
    for number, line in enumerate(lines[1:], 2):
        try:
            fields, row = _read(line, number)
        except ValueError, csv.Error:
            return {"gap": INVALID}
        rows.append(row)
        if fields in originals:
            copies.append((originals[fields], row))
        else:
            originals[fields] = row
            references[fields.reference][fields] = row
    for group in references.values():
        if reason := _compare(group):
            for row in group.values():
                if reason not in row["issues"]:
                    row["issues"].append(reason)
    for original, copy in copies:
        copy["issues"] = original["issues"]
        if not copy["issues"]:
            _link(original, copy, "Possible repeat", "Possible repeat")
    held = [row["number"] for row in rows if row["issues"]]
    return {
        "rows": rows,
        "header": lines[0],
        "held": held,
    }
