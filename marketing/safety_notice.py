"""Typeset the three-page safety hold notice for the public Documents example."""

from io import BytesIO

from pypdf import PdfWriter
from pypdf.annotations import Link
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

INK = ".149 .235 .204"
SAGE = ".271 .392 .325"
FILENAME = "Safety hold notice.pdf"
PAGES = (
    (
        "Safety hold notice",
        (
            ("Title", 36, 35, 211, "Safety hold notice"),
            ("Sans", 13, 36, 174, "Bay 4 | Issued 5 November 2026"),
            ("Sans", 13, 36, 147, "Forklift impact to a support column"),
            ("Sans", 12, 36, 96, "Reopening condition"),
            ("Sans", 12, 150, 96, "Page 2"),
            ("Sans", 12, 36, 74, "Release record"),
            ("Sans", 12, 150, 74, "Page 3"),
        ),
    ),
    (
        "Reopening condition",
        (
            ("Label", 8, 36, 222, "BAY 4 | RESTRICTED ACCESS"),
            ("Title", 33, 34, 166, "Reopening condition"),
            (
                "Title",
                19,
                36,
                118,
                "Bay 4 remains closed until Safety signs the release.",
            ),
        ),
    ),
    (
        "Release record",
        (
            ("Label", 8, 36, 227, "BAY 4 | RECORDS"),
            ("Title", 34, 34, 177, "Release record"),
            (
                "Title",
                15,
                36,
                129,
                "Safety files the signed release with the incident record.",
            ),
            (
                "Title",
                15,
                36,
                102,
                "Dispatch records when the release reaches the crew.",
            ),
        ),
    ),
)
STATIONERY = """
.980 .969 .933 rg 0 0 540 324 re f
.663 .718 .647 RG .7 w 34 277 m 506 277 l 34 38 m 506 38 l S
"""


def safety_notice_pdf():
    writer = PdfWriter()
    fonts = DictionaryObject()
    for alias, name in (
        ("Title", "Times-Roman"),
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
        for face, size, x, y, words in (
            ("Label", 8, 35, 292, "NORTH QUAY WAREHOUSE"),
            ("Sans", 9, 438, 292, "Hold NQ-041"),
            ("Sans", 8, 35, 20, "Fictional safety record"),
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
        {"/Title": "Safety hold notice", "/Author": "Pandect fictional examples"}
    )
    result = BytesIO()
    writer.write(result)
    return result.getvalue()
