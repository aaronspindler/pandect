"""A local receipt for one retained ZIP. Never promote members to evidence."""

from collections import Counter
from contextlib import nullcontext
from datetime import timedelta
from time import monotonic

from django.conf import settings

from core.analysis.errors import AnalysisError
from core.analysis.sources import output, source_item
from core.parser_contract import MAX_BYTES
from core.parsers import preview_slot, read_source, run_parser
from core.storage import verify_file_contents
from core.usage_budget import reserve_request
from document.bagit_parser import PAYLOAD, TAGS

VERSION = "1"
STATUSES = ("Missing", "Changed", "Unlisted", "Unchecked", "Verified")


def delivery_problem(item):
    if not item.original_filename.lower().endswith(".zip"):
        return "Choose a BagIt delivery saved as a .zip document."
    if item.byte_size > min(MAX_BYTES, settings.PANDECT_ANALYSIS_MAX_BYTES):
        return "The delivery exceeds the ZIP size limit."
    return ""


def verify_originals(sources, *, actor_id=None):
    """One deadline per selection. Interactive checks also share a preview slot."""
    (source,) = sources
    case_id = source.item.case_id
    if actor_id is not None and not reserve_request(
        "receipt-checks",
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
        verify_file_contents(source.item, case_id, deadline=deadline)


def verify(sources, parameters):
    (source,) = sources
    return build_receipt(source, *read_source(source))


def build_receipt(source, content, checksum):
    try:
        receipt = run_parser("bagit_receipt", content)
    except AnalysisError as error:
        if error.code == "malformed_input":
            raise AnalysisError("unsupported_bagit_delivery") from None
        raise
    entries = receipt["entries"]
    counts = Counter(entry["status"] for entry in entries)
    payload = [e for e in entries if e["path"].startswith("data/")]
    received = [e for e in payload if "bytes" in e]
    metadata = [
        e for e in entries if "bytes" in e and not e["path"].startswith("data/")
    ]
    warnings = receipt["warnings"]
    incomplete = bool(
        warnings or counts["Missing"] or counts["Changed"] or counts["Unlisted"]
    )
    if TAGS in receipt["manifests"]:
        coverage = (
            "Only metadata named in the tag manifest was compared. "
            "The tag manifest cannot check itself."
        )
    else:
        coverage = "No tag manifest was supplied. All metadata is unchecked."
    warnings.extend(
        [
            coverage,
            "A match shows agreement with the supplied list. It cannot authenticate "
            "the sender or establish that everything requested was supplied.",
        ]
    )
    details = {
        "Status": "Check discrepancies" if incomplete else "Listed files agree",
        "Reported source": source.item.source or "Not recorded",
        "Delivery SHA-256": checksum,
        "ZIP bytes": len(content),
        "BagIt version": receipt["version"],
        "Supported algorithm": "SHA-256",
        "Validator": f"Pandect BagIt receipt {VERSION}",
        "Package root": receipt["root"] or "ZIP root",
        "Metadata coverage": coverage,
    }
    items = [
        source_item(
            source,
            "Delivery details",
            text=source.item.original_filename,
            values=details,
        )
    ]
    for entry in sorted(entries, key=lambda e: STATUSES.index(e["status"])):
        path = entry["path"]
        values = {"Coverage": "Payload" if path.startswith("data/") else "Metadata"}
        position = {}
        if "line" in entry:
            position.update(manifest=entry["manifest"], line=entry["line"])
            values["Manifest line"] = f"{entry['manifest']} · line {entry['line']}"
            values["Expected SHA-256"] = entry["expected"]
        if "bytes" in entry:
            position["member"] = receipt["root"] + path
            values["Received bytes"] = entry["bytes"]
            values["Received SHA-256"] = entry["actual"]
        if entry["status"] == "Unchecked":
            values["Reason"] = (
                "Tag manifests cannot list themselves."
                if path == TAGS
                else "Outside tag manifest coverage."
            )
        items.append(
            source_item(
                source,
                entry["status"],
                text=path,
                anchors=[source.anchor(**position)],
                values=values,
            )
        )
    for item in items:
        item["report_only"] = True
    listed = sum(e.get("manifest") == PAYLOAD for e in payload)
    differences = [
        f"{counts[label]} {label.lower()}"
        for label in ("Missing", "Changed", "Unlisted")
        if counts[label]
    ]
    summary = (
        f"The manifest lists {listed} payload {'file' if listed == 1 else 'files'}. "
        f"The delivery contains {len(received)}."
    )
    if differences:
        summary += " Including metadata, " + ", ".join(differences) + "."
    elif incomplete:
        summary += " Coverage is incomplete."
    else:
        summary += " All listed checksums match."
    return output(
        summary,
        items=items,
        metrics={
            "Listed payload files": listed,
            "Received payload files": len(received),
            "Received payload bytes": sum(e["bytes"] for e in received),
            "Received metadata files": len(metadata),
            "Received metadata bytes": sum(e["bytes"] for e in metadata),
            **{label: counts[label] for label in STATUSES},
        },
        warnings=warnings,
        outcome="partial" if incomplete else "complete",
    ) | {"manifests": receipt["manifests"]}
