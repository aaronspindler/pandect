"""Read supported statement and app order layouts only in the isolated parser."""

import json
from contextlib import closing
from itertools import groupby

from core.parser_contract import valid_region

TITLE = "Statement activity"
COLUMNS = ["Line", "Posted", "Authorized", "Reference", "Party", "Kind"]
ORDER_TITLE = "App order history"
ORDER_COLUMNS = ["Line", "Date", "Service period", "Order", "Product", "Event"]
HEADINGS = {TITLE: COLUMNS, ORDER_TITLE: ORDER_COLUMNS}
BOOKED = ["Line", "Booked", "Authorized", "Reference", "Vendor", "Kind"]
UNITS = {"Amount (CAD)": "CAD", "Amount (USD)": "USD", "Net (CAD)": "CAD"}
MAX_LAYOUT_BYTES = 512 * 1024
LAYOUT_LIMIT = "Statement layout limit reached. Check the original page."
UNCLEAR = "Could not verify statement headings or reading order. Check the page."


def statement_unit(title, columns, *, booked=True):
    """Keep each heading set intact, including when checking saved reviews."""
    labels = [cell["text"] for cell in columns[:-1]]
    amount = columns[-1]["text"]
    alternate = booked and title == TITLE and labels == BOOKED
    if not alternate and labels != HEADINGS.get(title):
        raise ValueError
    if amount.split()[:1] != ["Amount"] and not (
        alternate and amount.split()[:1] == ["Net"]
    ):
        raise ValueError
    return UNITS.get(amount)


def _lines(page, text):
    """Use the same coordinate system as the preview, with no rotation or crop."""
    import pypdfium2 as pdfium

    width, height = page.get_size()
    if (
        page.get_rotation()
        or not all(0 < size <= 1_000_000 for size in (width, height))
        or page.get_bbox() != (0, 0, width, height)
    ):
        raise ValueError
    objects = []
    with closing(page.get_textpage()) as textpage:
        for obj in page.get_objects(max_depth=1, textpage=textpage):
            if len(objects) >= 280:
                raise OverflowError
            if (
                not isinstance(obj, pdfium.PdfTextObj)
                or pdfium.raw.FPDFTextObj_GetTextRenderMode(obj) != 0
            ):
                raise ValueError
            matrix = obj.get_matrix()
            literal = obj.extract().strip()
            left, bottom, right, top = obj.get_bounds()
            # PostgreSQL JSONB drops the sign of zero. Keep replayed regions identical.
            region = [
                round(n, 6) or 0.0
                for n in (
                    left / width,
                    1 - top / height,
                    right / width,
                    1 - bottom / height,
                )
            ]
            if (
                not valid_region(region)
                or matrix.b
                or matrix.c
                or matrix.a <= 0
                or matrix.d <= 0
                or not 0 < len(literal) <= 160
                or not literal.isascii()
                or not literal.isprintable()
            ):
                raise ValueError
            cell = {"text": literal, "region": region, "object": len(objects)}
            objects.append((matrix.f, matrix.e, cell))
    # The other decoder must corroborate the complete text, in drawing order.
    drawn = "".join(obj[2]["text"] for obj in objects)
    if "".join(drawn.split()) != "".join(text.split()):
        raise ValueError
    objects.sort(key=lambda obj: (-obj[0], obj[1]))
    bottom = 0
    for _, line in groupby(objects, key=lambda obj: obj[0]):
        cells = [(x, cell) for _, x, cell in line]
        regions = [cell["region"] for _, cell in cells]
        if min(r[1] for r in regions) < bottom or any(
            a[2] >= b[0] for a, b in zip(regions, regions[1:], strict=False)
        ):
            raise ValueError
        bottom = max(r[3] for r in regions)
        yield cells


def _statement(lines, next_line, booked):
    fields, issues = [], []
    for line in lines:
        label = line[0][1]
        if len(line) == 1 and label["text"] in HEADINGS:
            break
        if label["text"] not in ("Account:", "Period:") or any(
            field["label"]["text"] == label["text"] for field in fields
        ):
            raise ValueError
        value = line[1][1] if len(line) == 2 else None
        if value is None:
            issues.append(
                f"Unclear {label['text'][:-1].lower()} field. Check the page."
            )
        fields.append({"label": label, "value": value})
    else:
        raise ValueError
    positions, columns = zip(*next(lines), strict=True)
    title = label["text"]
    if title == ORDER_TITLE and not any(
        f["label"]["text"] == "Account:" for f in fields
    ):
        issues.append("No store account label on this page.")
    unit = statement_unit(title, columns, booked=booked)
    if not unit:
        issues.append("Currency unclear on this page. Check the amount heading.")
    rows, footnote = [], None
    for line in lines:
        if footnote:
            raise ValueError
        if len(line) == 1 and line[0][1]["text"].startswith("* "):
            footnote = line[0][1]
            continue
        cells = [None] * len(columns)
        for x, cell in line:
            matches = [i for i, pos in enumerate(positions) if abs(x - pos) <= 2]
            if len(matches) != 1 or cells[matches[0]]:
                raise ValueError
            index = matches[0]
            # A long value can run into a blank column without touching any ink.
            if index + 1 < len(columns) and (
                cell["region"][2] >= columns[index + 1]["region"][0]
            ):
                raise ValueError
            cells[index] = cell
        if not cells[0] or not cells[0]["text"].isdecimal():
            raise ValueError
        number = int(cells[0]["text"])
        if next_line is not None and number != next_line:
            issues.append(f"Expected line {next_line} but found line {number}.")
        next_line = number + 1
        optional = {2}
        if title == ORDER_TITLE and cells[5]:
            event = cells[5]["text"]
            if event == "Installation":
                optional.add(6)
            elif event.startswith("Bundle of "):
                optional.add(4)
        if any(cell is None for i, cell in enumerate(cells) if i not in optional):
            issues.append(f"Missing fields on line {number}.")
        rows.append(cells)
    if not rows:
        issues.append("No statement rows found under this heading.")
    if not footnote and any(
        cell and cell["text"].endswith("*") for row in rows for cell in row
    ):
        issues.append("No matching footnote on this page.")
    return {
        "fields": fields,
        "heading": label,
        "columns": columns,
        "unit": unit,
        "rows": rows,
        "footnote": footnote,
        "issues": issues,
    }, next_line


def add_statement_layout(content, pages, budget, *, booked=True):
    if not any(
        ("Amount" in page["text"] and any(title in page["text"] for title in HEADINGS))
        or (booked and TITLE in page["text"] and "Net" in page["text"])
        for page in pages
    ):
        return
    import pypdfium2 as pdfium

    next_line = 1
    try:
        with pdfium.PdfDocument(content) as document:
            if len(document) != len(pages):
                raise pdfium.PdfiumError
            for page in pages:
                try:
                    if budget <= 0:
                        raise OverflowError
                    with closing(document[page["page"] - 1]) as original:
                        layout, next_line = _statement(
                            _lines(original, page["text"]), next_line, booked
                        )
                    layout["parser"] = f"PDFium {pdfium.PDFIUM_INFO}"
                    budget -= len(json.dumps(layout))
                    if budget < 0:
                        raise OverflowError
                    page["statement"] = layout
                except OverflowError:
                    page["layout_gap"] = LAYOUT_LIMIT
                    next_line = None
                except ValueError, StopIteration, pdfium.PdfiumError:
                    page["layout_gap"] = UNCLEAR
                    next_line = None
    except pdfium.PdfiumError:
        for page in pages:
            page["layout_gap"] = UNCLEAR
