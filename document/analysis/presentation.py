"""Source and page order for native document text."""

from itertools import chain
from uuid import UUID

from core.analysis.presentation import group_by_source, prioritize_measurements
from core.analysis.published import (
    latest_successful_run_id,
    published_passages,
    successful_results,
)
from core.analysis.sources import source_id
from core.parser_contract import valid_region
from document.analysis.transactions import add_transactions
from document.statement import COLUMNS, ORDER_TITLE, statement_unit
from document.travel_parser import LABELS as FLIGHT_FIELDS


def _statement_cells(layout):
    """Restored results can have incomplete tables or ambiguous object numbers."""
    try:
        columns, rows = layout["columns"], layout["rows"]
        if (
            not layout["heading"]
            or len(columns) != len(COLUMNS) + 1
            or not all(columns)
            or not isinstance(layout["issues"], list)
            or any(len(row) != len(columns) or not row[0] for row in rows)
        ):
            return {}
        cells = chain(
            (field[key] for field in layout["fields"] for key in ("label", "value")),
            (layout["heading"], layout["footnote"]),
            columns,
            chain.from_iterable(rows),
        )
        objects = {}
        for cell in cells:
            if cell is None:
                continue
            position = cell["object"]
            if (
                type(position) is not int
                or position in objects
                or not isinstance(cell["text"], str)
                or not valid_region(cell["region"])
            ):
                return {}
            objects[position] = cell
        return objects
    except KeyError, TypeError:
        return {}


def _verified_pages(saved):
    """Rebuild comparisons once, including targets outside the current page."""
    pages = []
    try:
        for item in saved:
            layout = item.get("statement")
            if layout and (
                not _statement_cells(layout)
                or statement_unit(layout["heading"]["text"], layout["columns"])
                != layout["unit"]
            ):
                return None
            pages.append(
                {
                    "statement": layout,
                    "values": item["values"],
                    "source_ids": item["source_ids"],
                }
            )
        if add_transactions(pages):
            return None
        if all(
            page.get("transactions") == item.get("transactions")
            for page, item in zip(pages, saved, strict=True)
        ):
            return pages
    except AttributeError, IndexError, KeyError, TypeError, ValueError:
        pass
    return None


def current_statement_results(case):
    return successful_results(case).filter(
        run__operation="native_text",
        run__status__in=("complete", "partial"),
        run_id=latest_successful_run_id(case, "run__equivalence_key"),
    )


def transaction_rows(result):
    """Return bank activity for time comparisons after verifying every page."""
    saved = result.data["items"]
    pages = _verified_pages(saved)
    if not pages:
        return {}
    originals = {source["id"]: source for source in result.run.inputs}
    rows = {}
    for index, page in enumerate(pages):
        if not (review := page.get("transactions")):
            continue
        values = page["values"]
        (key,) = page["source_ids"]
        source = originals[key]
        number = values["Page"]
        if (
            source["kind"] != "document"
            or source_id({"kind": "document", "id": source["evidence_id"]}) != key
            or source["sha256"] != values["Input SHA-256"]
            or values["Method"] != "Native text extraction"
            or type(number) is not int
            or not 1 <= number <= 100
            or saved[index]["anchors"] != [{"source_id": key, "page": number}]
        ):
            return {}
        if page["statement"]["heading"]["text"] == ORDER_TITLE:
            continue
        for entry, cells in zip(
            review["entries"], page["statement"]["rows"], strict=True
        ):
            if "context" not in entry and entry["kind"]:
                rows[f"{index}.{entry['line_object']}"] = {
                    "document_id": source["evidence_id"],
                    "sha256": source["sha256"],
                    "index": index,
                    "page": number,
                    "line_region": cells[0]["region"],
                    "version": review["version"],
                    "duplicate_document": review["duplicate_document"],
                    "layout_issues": page["statement"]["issues"],
                    **entry,
                }
    return rows


def verify_statement_reviews(items, saved):
    if not any("transactions" in item for item in items):
        return
    pages = _verified_pages(saved)
    for item in items:
        if item.pop("transactions", None) is not None:
            if pages:
                item["transactions"] = pages[item["index"]]["transactions"]
            else:
                item["measurement_note"] = (
                    "The saved transaction review is unavailable."
                )


def reference_links(source, anchors):
    """One returnable link for each distinct page, header or physical CSV row."""
    if source.kind != "document":
        return []
    links = {}
    for anchor in anchors:
        page = anchor.get("page")
        line = anchor.get("line_start") or anchor.get("source_row")
        if type(page) is int and 1 <= page <= 100:
            links[f"Page {page}"] = (
                f"{source.url}?document_page={page}#document-preview"
            )
        elif type(line) is int and 1 <= line <= 65536:
            end = anchor.get("line_end")
            label = f"Row {line}" if anchor.get("source_row") else f"Line {line}"
            if type(end) is int and line < end <= 65536:
                label = f"Lines {line}–{end}"
            links[label] = f"{source.url}?reference_line={line}#reference-line"
    return [{"label": label, "url": url} for label, url in links.items()]


def present(operation, items, formatter):
    for item in items:
        if operation == "droid_report":
            prioritize_measurements(
                item,
                "Reason",
                "Pandect check",
                "CSV line",
                "DROID status",
                "DROID method",
                "Reported extension",
                "Signature set version",
                "Candidates",
            )
        if operation == "email_attachments":
            prioritize_measurements(
                item,
                "MIME part",
                "Reported name",
                "Name warning",
                "Reported type",
                "Transfer encoding",
                "Decoded bytes",
            )
        if operation == "email_references":
            prioritize_measurements(item, "Referenced ID", "Role", "Review", "Reason")
        elif operation == "exhibit_inventory":
            prioritize_measurements(
                item,
                "Exhibit",
                "Report text",
                "IPED row",
                "Bookmark",
                "Marcador",
                "Reported name",
                "Reason",
                "Repeated label",
                "Repeated TrackId",
            )
        else:
            prioritize_measurements(item, "Coverage", "Status", "Reason")
        if operation == "bagit_receipt":
            prioritize_measurements(
                item,
                "Manifest line",
                "Received bytes",
                "Reported source",
                "BagIt version",
            )
        if operation == "travel_history" and len(item["sources"]) == 1:
            item["flight_fields"] = [
                anchor | {"label": FLIGHT_FIELDS[key]}
                for anchor in item["sources"][0]["anchors"]
                if isinstance(key := anchor.get("field"), str) and key in FLIGHT_FIELDS
            ]
        if layout := item.get("statement"):
            if not _statement_cells(layout):
                item.pop("statement")
                item["measurement_note"] = "The saved statement layout is unavailable."
                continue
            item["app_orders"] = layout["heading"]["text"] == ORDER_TITLE
            item["short_value"] = ""
            rows = layout["rows"]
            if reviews := item.get("transactions"):
                entries = reviews["entries"]
                item["review_count"] = sum(
                    bool(entry["issues"] or entry.get("comparisons"))
                    for entry in entries
                )
            else:
                entries = [None] * len(rows)
            item["statement_rows"] = [
                (list(zip(layout["columns"], row, strict=True)), entry)
                for row, entry in zip(rows, entries, strict=True)
            ]
    if operation in {"email_references", "exhibit_inventory"}:
        return [{"items": items}]
    return group_by_source(items)


def statement_cell(case, item, page, address):
    """Resolve a position on this published page, never coordinates from a URL."""
    from core.analysis.catalogue import raw_finding_item

    if item.is_archived or len(address) > 50:
        return None
    try:
        result_key, index, position = address.split(".")
        result_id, index, position = UUID(result_key), int(index), int(position)
    except ValueError:
        return None
    key = source_id({"kind": "document", "id": item.pk})
    anchors = [{"source_id": key, "page": page}]
    entry = (
        published_passages(case)
        .filter(
            result_id=result_id,
            result__run__operation="native_text",
            kind="document",
            evidence_id=item.pk,
            evidence_sha256=item.sha256,
            anchors=anchors,
            item_index=index,
        )
        .values_list(raw_finding_item(), flat=True)
        .first()
    )
    # The passage is a lookup projection. Verify the canonical item independently.
    if (
        not isinstance(entry, dict)
        or entry.get("source_ids") != [key]
        or entry.get("anchors") != anchors
        or not isinstance(values := entry.get("values"), dict)
        or values.get("Input SHA-256") != item.sha256
        or values.get("Page") != page
        or values.get("Method") != "Native text extraction"
    ):
        return None
    return _statement_cells(entry.get("statement")).get(position)
