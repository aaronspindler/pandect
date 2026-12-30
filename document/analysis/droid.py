"""Compare supplied format claims with the selected originals, offline."""

import re
from collections import Counter, defaultdict
from contextlib import nullcontext
from datetime import timedelta
from hashlib import sha512
from time import monotonic

from django.conf import settings
from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError
from core.analysis.sources import output, source_item
from core.parser_contract import MAX_BYTES
from core.parsers import preview_slot, read_source, run_parser
from core.storage import verify_file_contents
from core.usage_budget import reserve_request
from document.droid_parser import MAX_REPORT
from document.email_parser import is_email_filename

MAX_ORIGINALS = 8
SELECTION_ERROR = (
    f"Choose one DROID .csv document and 1–{MAX_ORIGINALS} other originals."
)
REPEATED_ID = "Repeated report ID."
REPEATED_HASH = "More than one row or selected original has this checksum."
IDENTIFIED = "Reported identification"
UNSUPPORTED = "No preview for reported format"
HASH_LENGTH = {"SHA256_HASH": 64, "SHA512_HASH": 128}
MISSING_HEADERS = {
    "unsupported_image_format": {"image/jpeg", "image/png"},
    "unsupported_document_format": {"application/pdf"},
}
PREVIEW_TYPES = {
    "JPEG": "image/jpeg",
    "MPO": "image/jpeg",
    "PNG": "image/png",
    "PDF": "application/pdf",
}
# Count only specific formats outside both preview profiles. Generic MIME
# strings and decoder failures are insufficient evidence for this explanation.
NO_PREVIEW = {"image/tiff", "image/gif", "image/bmp", "image/webp", "application/zip"}


def is_report(kind, item):
    return kind == "document" and item.original_filename.lower().endswith(".csv")


def selected_files(sources):
    reports, originals = [], []
    for source in sources:
        if (
            source.kind not in {"document", "image"}
            or source.derived_result_id
            or source.attachment
        ):
            raise ValidationError("Choose original documents or images.")
        if is_report(source.kind, source.item):
            reports.append(source)
        else:
            originals.append(source)
    if len(reports) != 1 or not 1 <= len(originals) <= MAX_ORIGINALS:
        raise ValidationError(SELECTION_ERROR)
    if reports[0].item.byte_size > MAX_REPORT:
        raise ValidationError("Choose a DROID report up to 512 KiB.")
    if sum(s.item.byte_size for s in sources) > min(
        MAX_BYTES, settings.PANDECT_ANALYSIS_MAX_BYTES
    ):
        raise ValidationError(
            "Together the files exceed the comparison limit.",
            code="source_material_limit",
        )
    return reports[0], originals


def _preview(source, content):
    # The retained kind alone selects the existing decoder. Do not prepare
    # derivatives, render PDF pages or inspect embedded files for this check.
    if source.kind == "document" and is_email_filename(source.item.original_filename):
        return "Skipped email structure", "skipped"
    try:
        result = run_parser(
            f"{source.kind}_preview", content, options={"check_only": True}
        )
    except AnalysisError as error:
        if error.code == "malformed_input":
            return "Could not decode the original", "failed"
        if error.code in {
            "image_pixel_limit",
            "document_page_limit",
            "extracted_text_limit",
        }:
            return "Preview limit exceeded", "failed"
        raise
    if result["status"] == "complete":
        return result["format"], "readable"
    reason = result["reason"]
    if reason in MISSING_HEADERS:
        return f"Unsupported {source.kind} format", reason
    return reason.replace("_", " ").capitalize(), "failed"


def _binding(row, column, ids, hashes, selected):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", row["id"]):
        return None, "Missing or invalid report ID."
    if ids[row["id"]] > 1:
        return None, REPEATED_ID
    if row["type"] not in {"File", "Container"}:
        return None, "This row does not describe a file or container."
    if column not in HASH_LENGTH:
        return None, "The report lacks a labelled SHA-256 or SHA-512 column."
    digest = row["hash"].lower()
    if len(digest) != HASH_LENGTH[column] or not re.fullmatch("[0-9a-f]+", digest):
        return None, "Missing or invalid checksum."
    matches = selected.get(digest, [])
    if hashes[digest] > 1 or len(matches) > 1:
        return None, REPEATED_HASH
    if not matches:
        return None, "No selected original has this checksum."
    if row["size"] != str(matches[0].item.byte_size):
        return None, "Reported size is missing or differs from the original."
    return matches[0], ""


def _assessment(row, preview, state):
    formats = row["formats"]
    if row["status"] != "Done":
        return "Incomplete scan", "The supplier did not report a finished check."
    if row["count"] != str(len(formats)):
        return (
            "Incomplete scan",
            "Check the reported count against the supplied candidates.",
        )
    if len(formats) > 1:
        return "Conflicting candidates", "DROID lists more than one possible format."
    if not formats:
        return "Unknown format", "DROID supplied no candidate."
    if row["method"] == "Extension":
        return "Extension only", "The identification rests on the file extension."
    candidate = formats[0]
    if (
        row["method"] not in {"Signature", "Container"}
        or not candidate["PUID"].strip()
        or not candidate["Format"].strip()
    ):
        return (
            "Incomplete scan",
            "Missing identifier, format name or supported identification method.",
        )
    mime = candidate["MIME type"].lower()
    if preview == "UTF-8" and (mime in PREVIEW_TYPES.values() or mime in NO_PREVIEW):
        return (
            "Conflicting results",
            "Pandect read UTF-8 text but DROID reports a binary format.",
        )
    if preview in PREVIEW_TYPES and mime and PREVIEW_TYPES[preview] != mime:
        return (
            "Conflicting results",
            "The reported MIME type differs from the format Pandect read.",
        )
    if mime in MISSING_HEADERS.get(state, ()):
        return "Conflicting results", "Pandect did not find the expected file header."
    if state in MISSING_HEADERS and mime in NO_PREVIEW:
        return (
            UNSUPPORTED,
            "The reported format falls outside Pandect’s image and document previews.",
        )
    if state == "skipped":
        return "Preview unchecked", "The comparison skips email structure."
    if state != "readable":
        return (
            "Preview unresolved",
            "The reported identification alone cannot explain the preview failure.",
        )
    return (
        IDENTIFIED,
        "Pandect read the original. Check the supplied identification against it.",
    )


def _claims(row, column):
    return {
        "CSV line": row["line"],
        "DROID ID": row["id"] or "Missing",
        "Reported name": row["name"] or "Missing",
        "Reported extension": row["extension"] or "None supplied",
        "Extension mismatch": row["mismatch"] or "Unknown",
        "Resource": row["type"] or "Unknown",
        "DROID method": row["method"] or "Unknown",
        "DROID status": row["status"] or "Unknown",
        "Signature set version": row["signature"] or "Unknown",
        "Reported bytes": row["size"] or "Unknown",
        "Hash column": column,
        "Reported checksum": row["hash"] or "Missing",
        "Reported format count": row["count"] or "Unknown",
        "Candidates": row["formats"],
    }


def verify_originals(sources, *, actor_id=None):
    """One deadline per selection. Interactive checks also share a preview slot."""
    case_id = sources[0].item.case_id
    if actor_id is not None and not reserve_request(
        "droid-checks",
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


def compare(sources, parameters, *, report_progress, read=read_source):
    report, originals = selected_files(sources)
    content, checksum = read(report)
    try:
        parsed = run_parser("droid_report", content)
    except AnalysisError as error:
        if error.code in {"malformed_input", "input_limit"}:
            raise AnalysisError("unsupported_droid_report") from None
        raise
    rows, column = parsed["rows"], parsed["hash_column"]
    selected = defaultdict(list)
    previews = {}
    for index, original in enumerate(originals, 1):
        data, digest = read(original)
        if column == "SHA512_HASH":
            digest = sha512(data).hexdigest()
        selected[digest].append(original)
        previews[original.id] = _preview(original, data)
        report_progress(index * 90 // len(originals))

    ids = Counter(row["id"] for row in rows)
    hashes = Counter(row["hash"].lower() for row in rows)
    bound = {}
    ambiguous, unbound = [], []
    for row in rows:
        original, problem = _binding(row, column, ids, hashes, selected)
        if original is None:
            repeated = problem in {REPEATED_ID, REPEATED_HASH}
            group = ambiguous if repeated else unbound
            group.append(
                source_item(
                    report,
                    "Ambiguous row" if repeated else "Unbound row",
                    anchors=[report.anchor(line=row["line"])],
                    values={"Reason": problem, **_claims(row, column)},
                )
            )
        else:
            bound[original.id] = row

    failed = explained = 0
    partial = bool(unbound or ambiguous)
    items = []
    for original in originals:
        preview, state = previews[original.id]
        failed += state not in {"readable", "skipped"}
        item = source_item(
            original,
            "No verified row",
            text=original.item.original_filename,
            values={
                "Pandect check": preview,
                "Original SHA-256": original.item.sha256,
                "Original bytes": original.item.byte_size,
            },
        )
        if row := bound.get(original.id):
            label, reason = _assessment(row, preview, state)
            item["label"] = label
            explained += label == UNSUPPORTED
            if row["mismatch"] == "true":
                reason += " DROID flags a mismatch with the reported extension."
            if row["name"] != original.item.original_filename:
                reason += " The reported name differs from the retained name."
            item["values"].update({"Reason": reason, **_claims(row, column)})
            item["source_ids"].append(report.id)
            item["anchors"].append(report.anchor(line=row["line"]))
        if item["label"] not in {IDENTIFIED, UNSUPPORTED}:
            partial = True
        items.append(item)
    items.extend(ambiguous)
    items.extend(unbound)
    if not rows:
        items.append(
            source_item(report, "No report rows", text=report.item.original_filename)
        )
    for item in items:
        item["report_only"] = True
    summary = f"Matched by size and checksum · {len(bound)} of {len(originals)}."
    if failed:
        noun = "check" if failed == 1 else "checks"
        summary += f" DROID may explain {explained} of {failed} failed preview {noun}."
    return output(
        summary,
        items=items,
        metrics={
            "Report SHA-256": checksum,
            "Supplied rows": len(rows),
            "Ambiguous rows": len(ambiguous),
            "Unbound rows": len(unbound),
            "Originals without a verified row": len(originals) - len(bound),
            "Failed preview checks": failed,
            "Possible format explanations": explained,
        },
        warnings=[
            "DROID results are supplier claims. A mismatch cannot establish "
            "intent or safety.",
            "Pandect checks images and document structure without rendering pages. "
            "Email structure is skipped. Paths and links stay inert.",
        ],
        outcome="partial" if partial else "complete",
    )
