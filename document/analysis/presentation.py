"""Source and page order for native document text."""

from itertools import chain
from uuid import UUID

from core.analysis.presentation import group_by_source, prioritize_measurements
from core.analysis.published import published_passages
from core.analysis.sources import source_id
from core.parser_contract import valid_region
from document.statement import COLUMNS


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


def present(operation, items, formatter):
    for item in items:
        prioritize_measurements(item, "Coverage", "Status", "Reason")
        if layout := item.get("statement"):
            if not _statement_cells(layout):
                item.pop("statement")
                item["measurement_note"] = "The saved statement layout is unavailable."
                continue
            item["short_value"] = ""
            item["statement_rows"] = [
                list(zip(layout["columns"], row, strict=True)) for row in layout["rows"]
            ]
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
