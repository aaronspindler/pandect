"""Test-only inspection of the two selected tables in the synthetic SIARD 2.2 study."""

import re
import stat
import sys
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

META = "http://www.bar.admin.ch/xmlns/siard/2/metadata.xsd"
TABLE = "http://www.bar.admin.ch/xmlns/siard/2/table.xsd"
MARKER = "header/siardversion/2.2/"
LIMIT = 192 * 1024
INVOICES = "Ledger.Invoices"
PAYMENTS = "Ledger.Payments"
FIELDS = {
    INVOICES: ["company", "number", "billed_chf"],
    PAYMENTS: ["receipt", "account", "ref", "paid_chf"],
}


def require(condition):
    if not condition:
        raise ValueError("Outside the generated profile")


def value(node, tag):
    (field,) = node.findall(tag)
    require(not len(field) and field.text)
    return field.text


def xml(data, namespace):
    text = data.decode("utf-8")
    require("<!" not in text and "<?" not in text and "\0" not in text)
    depth = nodes = 0
    events = ElementTree.iterparse(BytesIO(data), events=("start", "end"))
    for event, element in events:
        if event == "start":
            depth += 1
            nodes += 1
            require(
                depth <= 12
                and nodes <= 1024
                and element.tag.startswith(f"{{{namespace}}}")
            )
            element.tag = element.tag.removeprefix(f"{{{namespace}}}")
        else:
            depth -= 1
    return events.root


def read_members(content):
    require(len(content) <= LIMIT)
    files = {}
    with ZipFile(BytesIO(content)) as archive:
        require(len(archive.filelist) <= 16)
        require(sum(item.file_size for item in archive.filelist) <= 256 * 1024)
        for item in archive.filelist:
            name = item.filename
            require(
                item.orig_filename == name
                and name not in files
                and item.compress_type in {ZIP_STORED, ZIP_DEFLATED}
                and not item.flag_bits & 1
                and stat.S_IFMT(item.external_attr >> 16)
                in {0, stat.S_IFREG, stat.S_IFDIR}
                and item.file_size <= 65536
                and (
                    name == MARKER
                    or re.fullmatch(r"header/metadata\.(xml|xsd)", name)
                    or re.fullmatch(
                        r"content/schema[12]/(table[12])/\1\.(xml|xsd)", name
                    )
                )
            )
            with archive.open(item) as member:
                files[name] = member.read(65537)
            require(len(files[name]) == item.file_size)
    require(files[MARKER] == b"")
    return files


def selected_rows(data, columns, selected):
    root = xml(data, TABLE)
    require(
        root.tag == "table" and root.attrib == {"version": "2.2"} and len(root) <= 64
    )
    rows, external = [], []
    for index, row in enumerate(root, 1):
        require(row.tag == "row")
        values = dict.fromkeys(selected)
        previous = 0
        for cell in row:
            require(not len(cell) and re.fullmatch("c[1-9]", cell.tag))
            position = int(cell.tag[1:])
            require(previous < position <= len(columns))
            previous = position
            field = columns[position - 1]
            if "file" in cell.attrib:
                require(field == "copy")
                external.append([index, cell.tag])
            elif field in selected:
                require(not cell.attrib and len(cell.text or "") <= 64)
                values[field] = cell.text or ""
        rows.append(values)
    return rows, external


def parse(operation, content, options):
    files = read_members(content)
    root = xml(files["header/metadata.xml"], META)
    require(root.tag == "siardArchive" and root.get("version") == "2.2")
    inventory = {}
    used = {MARKER, "header/metadata.xml", "header/metadata.xsd"}
    for schema in root.findall("schemas/schema"):
        folder = value(schema, "folder")
        require(re.fullmatch("schema[12]", folder))
        for table in schema.findall("tables/table"):
            sub = value(table, "folder")
            require(re.fullmatch("table[12]", sub))
            path = f"content/{folder}/{sub}/{sub}.xml"
            require(path not in used)
            used.add(path)
            used.add(path.removesuffix(".xml") + ".xsd")
            name = f"{value(schema, 'name')}.{value(table, 'name')}"
            require(name in {*FIELDS, "Legacy.Invoices"} and name not in inventory)
            declarations = table.findall("columns/column")
            columns = [value(c, "name") for c in declarations]
            expected = (
                FIELDS[PAYMENTS] + ["memo"]
                if name == PAYMENTS
                else FIELDS[INVOICES] + ["copy"]
            )
            require(columns == expected)
            for column, field in zip(declarations, columns, strict=True):
                kind = "DECIMAL(8,2)" if field.endswith("_chf") else "VARCHAR(32)"
                require(value(column, "type") == ("BLOB" if field == "copy" else kind))
            keys = table.findall("foreignKeys/foreignKey")
            require(len(keys) <= 1 and len(table.findall("primaryKey")) <= 1)
            references = [
                [value(r, "column"), value(r, "referenced")]
                for key in keys
                for r in key.findall("reference")
            ]
            info = inventory[name] = {
                "path": path,
                "declared": int(value(table, "rows")),
                "columns": columns,
                "primary": [c.text for c in table.findall("primaryKey/column")],
                "references": references,
                "rows": None,
                "external": [],
            }
            if keys:
                target = value(keys[0], "referencedSchema")
                info["target"] = f"{target}.{value(keys[0], 'referencedTable')}"
            require(0 <= info["declared"] <= 64)
            if name in FIELDS and path in files:
                selected = FIELDS[name]
                info["rows"], info["external"] = selected_rows(
                    files[path], columns, selected
                )
    return {
        "version": root.get("version"),
        "sha256": sha256(content).hexdigest(),
        "tables": inventory,
        "missing": sorted(used - files.keys()),
        "extra": sorted(files.keys() - used),
    }


if __name__ == "__main__":
    # Reuse the real transport and limits, without registering a production parser.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from core import parsers

    def offline(event, args):
        if event.startswith("socket."):
            raise SystemExit("Network access attempted")

    sys.addaudithook(offline)
    parsers.PARSER_MODULES["document"] = "document.tests.siard_archive"
    parsers._child()
