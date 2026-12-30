"""Document text with inspectable page and line coverage."""

import json

from core.analysis.errors import AnalysisError
from core.analysis.sources import output, source_item
from core.parser_contract import MAX_TEXT
from core.parsers import read_source, run_parser
from document.analysis.transactions import add_transactions, check_order_limits
from document.email_parser import is_email_filename
from document.statement import MAX_LAYOUT_BYTES, ORDER_TITLE
from document.web_archive import archive_format

MAX_EMAIL_MANIFEST_BYTES = 512 * 1024


def _pdf_item(source, page, common):
    values = common | {"Page": page["page"]}
    if page["native_text"]:
        label = "native text"
        values["Coverage"] = "Native text found"
    else:
        label = "no native text"
        values["Coverage"] = (
            "No native text. Scanned page text requires approved image recognition."
        )
    if page.get("layout_gap") and page["native_text"]:
        values["Coverage"] = "Native text found. " + page["layout_gap"]
    if layout := page.get("statement"):
        label = (
            "app order rows"
            if layout["heading"]["text"] == ORDER_TITLE
            else "statement rows"
        )
    item = source_item(
        source,
        f"Page {page['page']} · {label}",
        text=page["text"],
        anchors=[source.anchor(page=page["page"])],
        values=values,
    )
    if layout := page.get("statement"):
        item["statement"] = layout
    return item


def _email_item(source, parsed, common):
    return source_item(
        source,
        "Decoded email",
        text=parsed["text"],
        values=common
        | {
            "Method": "Email text extraction",
            "Message body": parsed["body_format"],
            "Coverage": parsed["coverage"],
            "Source attribution": "Sender, recipients and date are claims in the file.",
        },
    )


def native_text(sources, parameters):
    return extract_documents(sources, read_source)


def extract_documents(sources, read, *, booked=True):
    """Replay the same ordered extraction from retained or verified staged files."""
    items = []
    warnings = []
    unsupported = 0
    scanned_pages = 0
    incomplete_pages = 0
    incomplete_email = 0
    layout_budget = MAX_LAYOUT_BYTES
    email_budget = MAX_EMAIL_MANIFEST_BYTES
    layout_gaps = 0
    total_pages = 0
    total_text_bytes = 0
    supported = 0
    for source in sources:
        if (
            source.kind != "document"
            or source.attachment is not None
            or source.derived_result_id
        ):
            raise AnalysisError("unsupported_input")
        content, checksum = read(source)
        name = getattr(source.item, "original_filename", "")
        email = is_email_filename(name)
        try:
            parsed = run_parser(
                "document",
                content,
                options={
                    "layout_budget": layout_budget,
                    "email": email,
                    "booked": booked,
                    "archive": archive_format(name),
                },
            )
        except AnalysisError as error:
            if not email or error.code not in {
                "email_header_limit",
                "email_structure_limit",
                "malformed_input",
                "extracted_text_limit",
            }:
                raise
            parsed = {"status": "unsupported", "reason": error.code}
        if parsed["status"] == "unsupported":
            unsupported += 1
            items.append(
                {
                    "label": "Unsupported document input",
                    "text": "",
                    "source_ids": [source.id],
                    "anchors": [source.anchor()],
                    "values": {"Status": parsed["reason"], "Input SHA-256": checksum},
                }
            )
            continue
        supported += 1
        common = {
            "Method": "Native text extraction",
            "Parser": parsed["version"],
            "Decoded format": parsed["format"],
            "Input SHA-256": checksum,
        }
        if parsed["format"] == "PDF":
            total_pages += parsed["page_count"]
            for page in parsed["pages"]:
                if layout := page.get("statement"):
                    if layout["heading"]["text"] == ORDER_TITLE:
                        check_order_limits(sources)
                    layout_budget -= len(json.dumps(layout))
                if page.get("layout_gap") or (layout and layout["issues"]):
                    layout_gaps += 1
                if not page["native_text"]:
                    scanned_pages += 1
                    incomplete_pages += 1
                total_text_bytes += len(page["text"].encode())
                items.append(_pdf_item(source, page, common))
        elif parsed["format"] == "Email":
            total_text_bytes += len(parsed["text"].encode())
            item = _email_item(source, parsed, common)
            manifest = parsed["email_manifest"]
            size = len(json.dumps(manifest))
            if size <= email_budget:
                email_budget -= size
                item["email_manifest"] = manifest
                incomplete_email += parsed["partial"]
            else:
                item["values"]["Coverage"] += (
                    " Email metadata omitted at the size limit. Check the original."
                )
                incomplete_email += 1
            items.append(item)
        else:
            text = parsed["text"]
            total_text_bytes += len(text.encode())
            items.append(
                {
                    "label": "Native UTF-8 text",
                    "text": text,
                    "source_ids": [source.id],
                    "anchors": [
                        source.anchor(line_start=1, line_end=parsed["line_count"])
                    ],
                    "values": {
                        **common,
                        "Lines": parsed["line_count"],
                        "UTF-8 BOM removed in derived text": parsed["bom"],
                    },
                }
            )
        if total_text_bytes > MAX_TEXT:
            raise AnalysisError("extracted_text_limit")
        if len(items) > 5000:
            raise AnalysisError("result_limit")
    if total_pages:
        warnings.append(
            "PDF text layers may differ from the page you see and may omit text in "
            "pictures. Compare the text with the original page."
        )
    if scanned_pages:
        warnings.append(
            "Pages without native text need the approved image recognition check."
        )
    transaction_gap = add_transactions(items)
    if transaction_gap:
        warnings.append(transaction_gap)
    incomplete_orders = any(
        item.get("transactions", {}).get("incomplete_orders") for item in items
    )
    if incomplete_orders:
        warnings.append("Check the flagged app orders against the receipt.")
    if layout_gaps:
        warnings.append(
            "Some statement rows or fields could not be verified. "
            "Check the marked pages against the original."
        )
    if incomplete_pages:
        warnings.append(
            f"{incomplete_pages} PDF pages have missing or uncertain OCR text."
        )
    if unsupported:
        warnings.append(
            f"{unsupported} selected documents could not be read as UTF-8 text, "
            "unencrypted PDF or supported .eml."
        )
    has_text = any(item["text"].strip() for item in items)
    outcome = (
        "partial"
        if incomplete_pages
        or incomplete_email
        or layout_gaps
        or transaction_gap
        or incomplete_orders
        or (has_text and unsupported)
        else "complete"
        if has_text
        else "unsupported"
        if unsupported
        else "empty"
    )
    return output(
        f"Inspected {supported} supported documents and {total_pages} PDF pages.",
        items=items,
        metrics={
            "Selected documents": len(sources),
            "Supported documents": supported,
            "PDF pages": total_pages,
            "PDF pages without usable native text": scanned_pages,
            "PDF pages needing OCR review": incomplete_pages,
            "Emails with partial coverage": incomplete_email,
            "UTF-8 text bytes": total_text_bytes,
        },
        warnings=warnings,
        outcome=outcome,
    )
