"""Generate the two synthetic deliveries and a local review. Takes no user input."""

import csv
import json
from collections import defaultdict
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from core import parsers
from document.tests import siard_archive
from document.tests.siard_archive import INVOICES, MARKER, META, PAYMENTS, TABLE

# Separate tables in original export order. \N means SQL NULL, not an empty string.
CSV = {
    INVOICES: """company,number,billed_chf
A,0007,99.90
B,0007,10.00
A,0008,15.00
""",
    PAYMENTS: r"""receipt,account,ref,paid_chf
R9,A,0007,25.00
R9,A,0007,12.50
R8,B,0007,4.00
R7,\N,0007,8.00
R6,A,0900,5.00
R9,A,0007,25.00
""",
}
DICTIONARY = {
    INVOICES: {"declared": 3, "primary": ["company", "number"]},
    PAYMENTS: {
        "declared": 6,
        "primary": [],
        "target": INVOICES,
        "references": [["account", "company"], ["ref", "number"]],
    },
}
PRIMARY = (
    "<primaryKey><name>pk</name><column>company</column>"
    "<column>number</column></primaryKey>"
)
FOREIGN = """<foreignKeys><foreignKey><name>settles</name>
<referencedSchema>Ledger</referencedSchema><referencedTable>Invoices</referencedTable>
<reference><column>account</column><referenced>company</referenced></reference>
<reference><column>ref</column><referenced>number</referenced></reference>
</foreignKey></foreignKeys>"""
HEADER = "header/metadata.xml"
SCHEMA = (
    '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
    'elementFormDefault="qualified"'
)


def csv_delivery():
    tables = {}
    for name, source in CSV.items():
        reader = csv.DictReader(StringIO(source))
        tables[name] = {
            **DICTIONARY[name],
            "columns": reader.fieldnames,
            "path": name + ".csv",
            "sha256": sha256(source.encode()).hexdigest(),
            "rows": [
                {k: None if v == r"\N" else v for k, v in row.items()} for row in reader
            ],
        }
    return {
        "tables": tables,
        "sha256": sha256(json.dumps(DICTIONARY, sort_keys=True).encode()).hexdigest(),
    }


def members():
    # A small schema envelope stands in for the publisher's copyrighted metadata XSD.
    files = {
        MARKER: b"",
        "header/metadata.xsd": (
            f'{SCHEMA} targetNamespace="{META}">'
            '<xs:element name="siardArchive"/></xs:schema>'
        ).encode(),
    }
    tables = csv_delivery()["tables"]

    def table(name, schema, folder, extra, key, records):
        path = f"content/{schema}/{folder}/{folder}"
        columns = [*tables[name]["columns"], extra]
        root = ET.Element("table", xmlns=TABLE, version="2.2")
        for n, fields in enumerate(records):
            row = ET.SubElement(root, "row")
            for i, value in enumerate(fields.values(), 1):
                if value is not None:
                    ET.SubElement(row, f"c{i}").text = value
            if extra == "copy" and schema == "schema1" and not n:
                ET.SubElement(row, "c4", file="missing.bin", length="44")
            if extra == "memo":
                ET.SubElement(row, "c5").text = "Withheld memo"
        files[path + ".xml"] = ET.tostring(root)
        declarations = cells = ""
        for i, field in enumerate(columns, 1):
            sql, kind = "VARCHAR(32)", "xs:string"
            if field.endswith("_chf"):
                sql, kind = "DECIMAL(8,2)", "xs:decimal"
            if field == "copy":
                sql, kind = "BLOB", "blobType"
            declarations += f"<column><name>{field}</name><type>{sql}</type></column>"
            cells += f'<xs:element name="c{i}" type="{kind}" minOccurs="0"/>'
        files[path + ".xsd"] = f"""{SCHEMA} xmlns="{TABLE}" targetNamespace="{TABLE}">
<xs:complexType name="blobType"><xs:attribute name="file" type="xs:anyURI"/>
<xs:attribute name="length" type="xs:nonNegativeInteger"/></xs:complexType>
<xs:element name="table"><xs:complexType><xs:sequence>
<xs:element name="row" minOccurs="0" maxOccurs="unbounded"><xs:complexType>
<xs:sequence>{cells}</xs:sequence></xs:complexType></xs:element></xs:sequence>
<xs:attribute name="version" fixed="2.2"/></xs:complexType></xs:element>
</xs:schema>""".encode()
        return (
            f"<table><name>{name.split('.')[1]}</name><folder>{folder}</folder>"
            f"<columns>{declarations}</columns>{key}<rows>{len(root)}</rows></table>"
        )

    invoices = table(
        INVOICES, "schema1", "table1", "copy", PRIMARY, tables[INVOICES]["rows"]
    )
    payments = table(
        PAYMENTS, "schema1", "table2", "memo", FOREIGN, tables[PAYMENTS]["rows"]
    )
    legacy = table(
        INVOICES, "schema2", "table1", "copy", PRIMARY, tables[INVOICES]["rows"][:1]
    )
    files[HEADER] = f"""<siardArchive xmlns="{META}" version="2.2">
<dbname>Books</dbname><dataOwner>Fictional shop</dataOwner>
<dataOriginTimespan>2026-11</dataOriginTimespan><lobFolder>./outside/</lobFolder>
<archivalDate>2026-12-01</archivalDate><schemas>
<schema><name>Ledger</name><folder>schema1</folder><tables>{invoices}{payments}</tables></schema>
<schema><name>Legacy</name><folder>schema2</folder><tables>{legacy}</tables></schema>
</schemas><users><user><name>shop</name></user></users></siardArchive>""".encode()
    return files


def pack(files, method=ZIP_STORED):
    out = BytesIO()
    with ZipFile(out, "w") as archive:
        for name, data in files.items():
            archive.writestr(ZipInfo(name), data, compress_type=method)
    return out.getvalue()


def inspect_archive(content):
    with patch.object(parsers, "__file__", siard_archive.__file__):
        return parsers.run_parser("document", content)


def follow(delivery, *, number_only=False):
    """No candidate pairs unless both selected inputs and the mapping check out."""
    tables = delivery["tables"]
    if (
        delivery.get("missing")
        or delivery.get("extra")
        or not {INVOICES, PAYMENTS} <= tables.keys()
    ):
        return None
    invoices, payments = tables[INVOICES], tables[PAYMENTS]
    for table in (invoices, payments):
        if table["rows"] is None or len(table["rows"]) != table["declared"]:
            return None
    mapping = payments.get("references")
    if (
        invoices.get("primary") != ["company", "number"]
        or payments.get("target") != INVOICES
        or mapping != [["account", "company"], ["ref", "number"]]
    ):
        return None
    if number_only:
        mapping = mapping[1:]
    targets = defaultdict(list)
    for position, row in enumerate(invoices["rows"], 1):
        key = tuple(row[field] for _, field in mapping)
        if not number_only and (None in key or key in targets):
            return None
        targets[key].append(position)
    pairs, nulls, orphans = [], [], []
    for index, row in enumerate(payments["rows"], 1):
        key = tuple(row[field] for field, _ in mapping)
        if None in key:
            nulls.append(index)
        elif key not in targets:
            orphans.append(index)
        else:
            pairs.extend((position, index) for position in targets[key])
    return {"pairs": pairs, "nulls": nulls, "orphans": orphans}


def review():
    from django.template import Context, Engine

    deliveries = {"SIARD": inspect_archive(pack(members())), "CSV": csv_delivery()}
    for delivery in deliveries.values():
        delivery["result"] = follow(delivery)
        delivery["proposal"] = follow(delivery, number_only=True)
        if delivery["result"] is None:
            raise ValueError("Incomplete study inputs")
    template = Path(__file__).with_name("siard_review.html").read_text()
    return (
        Engine()
        .from_string(template)
        .render(Context({"deliveries": deliveries}, use_l10n=False))
    )


if __name__ == "__main__":
    print(review())
