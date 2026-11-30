"""Typeset the three-page invitation for the public Documents example."""

from io import BytesIO

from pypdf import PdfWriter
from pypdf.annotations import Link
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

# The three pages share the stationery and use the PDF reader's standard fonts.
INK = ".149 .235 .204"
SAGE = ".271 .392 .325"
PAGES = (
    (
        "An invitation to dinner",
        (
            ("Title", 36, 35, 191, "An invitation"),
            ("Italic", 39, 35, 149, "to dinner"),
            ("Sans", 12, 36, 96, "Dinner details"),
            ("Sans", 12, 150, 96, "Page 2"),
            ("Sans", 12, 36, 74, "Finding the room"),
            ("Sans", 12, 150, 74, "Page 3"),
        ),
    ),
    (
        "Dinner in the garden room",
        (
            ("Label", 8, 36, 222, "DINNER DETAILS"),
            ("Title", 33, 34, 166, "Dinner in the garden room"),
            ("Title", 19, 36, 118, "Dinner starts at 6 p.m. in the garden room."),
        ),
    ),
    (
        "Finding the room",
        (
            ("Label", 8, 36, 227, "ROOM DIRECTIONS"),
            ("Title", 34, 34, 177, "Finding the room"),
            ("Title", 15, 36, 129, "Use the courtyard entrance."),
            ("Title", 15, 36, 102, "The garden room is behind the glass doors."),
        ),
    ),
)
STATIONERY = """
.980 .969 .933 rg 0 0 540 324 re f
.663 .718 .647 RG .7 w 34 277 m 506 277 l 34 38 m 506 38 l S
"""
ARCH = """
.91 .93 .867 rg
359 77 m 359 177 l 359 210 385 236 418 236 c
451 236 477 210 477 177 c 477 77 l h B
359 177 m 477 177 l 418 77 m 418 236 l
359 123 m 477 123 l 418 177 m 376 217 l 418 177 m 460 217 l S
"""


def invitation_pdf():
    writer = PdfWriter()
    fonts = DictionaryObject()
    for alias, name in (
        ("Title", "Times-Roman"),
        ("Italic", "Times-Italic"),
        ("Sans", "Helvetica"),
        ("Label", "Helvetica-Bold"),
    ):
        fonts[NameObject("/" + alias)] = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/" + name),
            }
        )

    for number, (title, lines) in enumerate(PAGES, start=1):
        page = writer.add_blank_page(540, 324)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        drawing = [STATIONERY]
        if number == 1:
            drawing.append(ARCH)
        elif number == 2:
            drawing.append("1 w 37 88 m 73 88 l S")
        for face, size, x, y, words in (
            ("Label", 8, 35, 292, "THE GARDEN ROOM"),
            ("Sans", 9, 441, 292, "Dinner invitation"),
            ("Sans", 8, 35, 20, "Fictional invitation"),
            ("Sans", 8, 487, 20, f"{number} / 3"),
            *lines,
        ):
            color = SAGE if face in ("Label", "Sans") else INK
            spacing = 1.1 if face == "Label" else 0
            drawing.append(
                f"BT /{face} {size} Tf {spacing} Tc {color} rg "
                f"{x} {y} Td ({words}) Tj ET"
            )
        stream = DecodedStreamObject()
        stream.set_data("\n".join(drawing).encode("ascii"))
        page.replace_contents(stream)
        writer.add_outline_item(title, number - 1)
    writer.add_annotation(0, Link(rect=(34, 91, 201, 110), target_page_index=1))
    writer.add_annotation(0, Link(rect=(34, 69, 201, 88), target_page_index=2))
    writer.add_metadata(
        {"/Title": "An invitation to dinner", "/Author": "Pandect fictional examples"}
    )
    result = BytesIO()
    writer.write(result)
    return result.getvalue()
