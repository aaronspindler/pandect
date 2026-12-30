import csv
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from io import StringIO
from unicodedata import category, normalize

from django.http import HttpResponse
from django.template.loader import render_to_string


@dataclass(frozen=True, slots=True)
class PacketExhibit:
    title: str
    excerpt: str
    date: date | None
    kind: str
    citation: str = ""
    source_sha256: str = ""
    wording: str = ""


def packet_context(
    title: str, exhibits: Sequence[PacketExhibit], *, brief=None
) -> dict:
    """Prepare the reviewed disclosure fields without consulting case data."""
    indexed = list(enumerate(exhibits, start=1))
    chronology = sorted(
        indexed, key=lambda entry: (entry[1].date is None, entry[1].date)
    )
    return {
        "title": title,
        "brief": brief,
        "exhibits": indexed,
        "chronology": chronology,
        "includes_checksums": any(exhibit.source_sha256 for exhibit in exhibits),
    }


def render_packet(title: str, exhibits: Sequence[PacketExhibit], *, brief=None) -> str:
    return render_to_string(
        "core/evidence/packet_download.html",
        packet_context(title, exhibits, brief=brief),
    )


def _spreadsheet_cell(value):
    """Keep a visible marker even when a reader strips quotes or leading spaces."""
    if isinstance(value, str):
        for char in normalize("NFKC", value):
            if char in "=+-@\t\r\n":
                return "Text · " + value
            if not (char.isspace() or category(char) in {"Cf", "Cc"}):
                break
    return value


def exhibit_schedule(title, exhibits, brief):
    """Serialize only the approved exhibit fields. Preview and download share bytes."""
    rows = [
        {
            "schema": "pandect.exhibits.v1",
            "brief_title": title,
            "revision": brief["number"],
            "cutoff": brief["cutoff"].isoformat(),
            "number": number,
            "title": exhibit.title,
            "role": exhibit.kind,
            "date": exhibit.date.isoformat() if exhibit.date else "",
            "wording": exhibit.wording,
            "excerpt": exhibit.excerpt,
            "citation": exhibit.citation,
            "source_sha256": exhibit.source_sha256,
        }
        for number, exhibit in enumerate(exhibits, start=1)
    ]
    output = StringIO(newline="")
    writer = csv.writer(output, quoting=csv.QUOTE_ALL)
    writer.writerow(rows[0].keys())
    for row in rows:
        writer.writerow(_spreadsheet_cell(value) for value in row.values())
    return {
        "csv": output.getvalue(),
        "json": json.dumps(rows, ensure_ascii=False, indent=2),
    }


def packet_response(
    title: str, exhibits: Sequence[PacketExhibit], *, brief=None
) -> HttpResponse:
    return HttpResponse(
        render_packet(title, exhibits, brief=brief),
        headers={
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; sandbox"
            ),
            "X-Content-Type-Options": "nosniff",
        },
    )
