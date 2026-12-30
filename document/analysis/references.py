"""Explicit references within one frozen selection of retained originals."""

from collections import defaultdict
from contextlib import nullcontext
from datetime import timedelta
from time import monotonic

from django.conf import settings
from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.evidence.types import FILE_KINDS
from core.parser_contract import MAX_BYTES
from core.parsers import preview_slot, read_source, run_parser
from core.storage import verify_file_contents
from core.usage_budget import reserve_request
from document.email_parser import is_email_filename
from document.iped_parser import MAX_FILE, MAX_ROWS

OPERATIONS = {"email_references", "exhibit_inventory"}
MAX_FILES = 16


def check_count(operation, count):
    if operation == "email_references" and not 1 <= count <= MAX_FILES:
        raise ValidationError(f"Choose 1–{MAX_FILES} .eml documents.")
    if operation == "exhibit_inventory" and not 2 <= count <= MAX_FILES + 2:
        raise ValidationError(
            f"Choose one report, its IPED inventory and up to {MAX_FILES} other files."
        )


def validate_selection(operation, sources, parameters):
    check_count(operation, len(sources))
    if any(
        s.kind not in FILE_KINDS or s.derived_result_id or s.attachment for s in sources
    ) or len({s.id for s in sources}) != len(sources):
        raise ValidationError("Choose distinct original files.")
    if sum(s.item.byte_size for s in sources) > min(
        MAX_BYTES, settings.PANDECT_ANALYSIS_MAX_BYTES
    ):
        raise ValidationError(
            "Together the originals exceed the comparison size limit.",
            code="source_material_limit",
        )
    if operation == "email_references":
        if any(
            s.kind != "document" or not is_email_filename(s.item.original_filename)
            for s in sources
        ):
            raise ValidationError("Choose only .eml documents.")
        return

    if parameters.get("confirmed") is not True:
        raise ValidationError("Confirm the report, inventory and exhibit field.")
    selected = {s.id: s for s in sources}
    for key, suffix in (("report", ".pdf"), ("inventory", ".csv")):
        value = parameters.get(key)
        source = selected.pop(value, None) if isinstance(value, str) else None
        if (
            not source
            or source.kind != "document"
            or not source.item.original_filename.lower().endswith(suffix)
        ):
            raise ValidationError(f"Choose one {suffix} document as the {key}.")
        if key == "inventory" and source.item.byte_size > MAX_FILE:
            raise ValidationError("Choose an IPED export up to 256 KiB.")
    rows = parameters.get("rows", [])
    if (
        not isinstance(rows, list)
        or len(rows) > MAX_ROWS
        or any(type(r) is not int or not 2 <= r <= MAX_ROWS + 1 for r in rows)
        or len(rows) != len(set(rows))
    ):
        raise ValidationError("Choose distinct IPED row numbers from 2 to 129.")
    reference = parameters.get("reference")
    row = parameters.get("reference_row")
    if (row is not None or reference is not None) and (
        type(row) is not int
        or not 2 <= row <= MAX_ROWS + 1
        or rows
        and row not in rows
        or not isinstance(reference, str)
        or reference not in selected
    ):
        raise ValidationError(
            "Pair one supplied reference file with one selected IPED row."
        )


def verify_originals(sources, *, actor_id=None):
    """One deadline per selection. Interactive checks also share a preview slot."""
    case_id = sources[0].item.case_id
    if actor_id is not None and not reserve_request(
        "reference-checks",
        actor_id,
        case_id,
        installation_limit=144,
        account_limit=36,
        case_limit=72,
        window=timedelta(minutes=1),
    ):
        raise AnalysisError("reference_review_rate_limit")
    with preview_slot(actor_id, case_id) if actor_id is not None else nullcontext():
        deadline = monotonic() + (5 if actor_id is not None else 45)
        for source in sources:
            verify_file_contents(source.item, case_id, deadline=deadline)


def finding(label, anchors, values):
    return {
        "label": label,
        "source_ids": list(dict.fromkeys(a["source_id"] for a in anchors)),
        "anchors": anchors,
        "values": values,
        "report_only": True,
    }


def _in_cycle(identifier, parents):
    """Only direct parent claims form edges. A path back leaves the claim open."""
    pending = list(parents.get(identifier, ()))
    seen = set()
    while pending:
        current = pending.pop()
        if current == identifier:
            return True
        if current not in seen:
            seen.add(current)
            pending.extend(parents.get(current, ()))
    return False


def email_references(sources, parameters, *, report_progress, read=read_source):
    validate_selection("email_references", sources, parameters)
    headers = []
    claims = defaultdict(list)
    mentions = defaultdict(list)
    parents = defaultdict(set)
    unchecked = []
    for index, source in enumerate(sources, 1):
        raw, checksum = read(source)
        parsed = run_parser("email_references", raw)
        headers.append(source.anchor(sha256=checksum, **parsed))
        fields = parsed["fields"]
        own = next(
            (f["ids"][0] for f in fields if f["header"] == "Message-ID" and f["ids"]),
            None,
        )
        if parsed["issues"]:
            unchecked.append(
                finding(
                    "Incomplete email coverage",
                    [source.anchor(**field) for field in fields] or [source.anchor()],
                    {"Reason": " ".join(parsed["issues"]), "Email SHA-256": checksum},
                )
            )
        for field in fields:
            anchor = source.anchor(sha256=checksum, **field)
            for identifier in dict.fromkeys(field["ids"]):
                if field["header"] == "Message-ID":
                    claims[identifier].append(anchor)
                else:
                    mentions[identifier].append(anchor)
                    if own and field["header"] == "In-Reply-To":
                        parents[own].add(identifier)
        report_progress(index * 90 // len(sources))

    gaps, candidates = [], []
    for identifier, references in mentions.items():
        matches = claims[identifier]
        copies = len({anchor["sha256"] for anchor in matches})
        direct = {a["source_id"] for a in references if a["header"] == "In-Reply-To"}
        context = {a["source_id"] for a in references if a["header"] == "References"}
        cycle = _in_cycle(identifier, parents)
        if copies > 1:
            label = "Conflicting Message-ID claims"
        elif cycle:
            label = "Circular parent claim"
        elif unchecked:
            label = (
                "Candidate · incomplete coverage"
                if matches
                else "No match · incomplete coverage"
            )
        elif not matches:
            label = "No match in selection"
        elif len(matches) > 1:
            label = "Identical candidate copies"
        else:
            label = "One candidate"
        values = {
            "Referenced ID": identifier,
            "Role": "Claimed parent" if direct else "Thread context only",
            "In-Reply-To sources": len(direct),
            "References sources": len(context),
            "Claiming acquisitions": len(matches),
            "Different byte sequences": copies,
        }
        if cycle:
            values["Review"] = "The direct parent claims form a cycle."
        if any(
            len(set(a["ids"])) > 1 for a in references if a["header"] == "In-Reply-To"
        ):
            values["Multiple parents"] = "At least one reply names several parents."
        target = candidates if copies == 1 and not cycle and not unchecked else gaps
        target.append(finding(label, references + matches, values))

    return output(
        f"{len(gaps)} of {len(mentions)} referenced IDs need review across "
        f"{len(sources)} selected emails.",
        items=gaps + unchecked + candidates,
        metrics={
            "Selected emails": len(sources),
            "Referenced IDs": len(mentions),
            "IDs needing review": len(gaps),
            "Emails with incomplete coverage": len(unchecked),
        },
        warnings=[
            "In-Reply-To names claimed parents. References supplies thread context. "
            "An ID cannot prove identity, deletion or the contents of an unseen email."
        ],
        outcome="partial" if unchecked else "complete",
    ) | {"email_headers": headers}
