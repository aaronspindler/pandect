"""Read only the English or pt-BR FileList profile at IPED 1d3117ec."""

import csv
import re

MAX_ROWS = 128
MAX_FILE = 256 * 1024
ENGLISH = (
    "Name",
    "Link",
    "Size",
    "Extension",
    "Bookmark",
    "Category",
    "MD5",
    "SHA1",
    "Deleted",
    "Carved",
    "Accessed",
    "Modified",
    "Created",
    "Path",
    "TrackId",
)
PORTUGUESE = (
    "Nome",
    "Atalho",
    "Tamanho",
    "Ext",
    "Marcador",
    "Categoria",
    "MD5",
    "SHA1",
    "Deletado",
    "Recuperado",
    "Acesso",
    "Modificação",
    "Criação",
    "Caminho",
    "TrackId",
)


def inventory(content):
    """IPED strips control characters, so each record occupies one physical line."""
    if len(content) > MAX_FILE:
        return {"issue": "The IPED export exceeds 256 KiB."}
    try:
        text = content.decode("utf-8-sig")
    except UnicodeError:
        return {"issue": "The IPED export needs UTF-8."}
    if re.search(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f-\x9f]", text):
        return {"issue": "Unsupported control characters in the export."}
    lines = re.split(r"\r\n|\r|\n", text)
    if lines[-1] == "":
        lines.pop()
    if not lines or len(lines) > MAX_ROWS + 1:
        return {"issue": "Missing header or more than 128 IPED rows."}
    for separator, columns in ((",", ENGLISH), (";", PORTUGUESE)):
        if lines[0] == separator.join(f'"{name}"' for name in columns):
            break
    else:
        return {
            "issue": "Expected the 15 IPED columns in English or Brazilian Portuguese."
        }
    rows = []
    reader = csv.reader(lines[1:], delimiter=separator, strict=True)
    for number, line in enumerate(lines[1:], 2):
        try:
            cells = next(reader)
        except csv.Error, StopIteration:
            return {"issue": "Unreadable IPED quoting."}
        if reader.line_num != number - 1:
            return {"issue": "Unsupported multiline IPED row."}
        quoted = separator.join('"' + cell.replace('"', '""') + '"' for cell in cells)
        if (
            line != quoted
            or len(cells) != len(columns)
            or any(len(c) > 1024 for c in cells)
        ):
            rows.append({"line": number, "issue": "Unreadable or oversized row."})
            continue
        name, _, size, _, bookmark, _, md5, sha1, *_, path, track = cells
        row = {
            "line": number,
            "name": name,
            "bookmark": bookmark,
            "path": path,
            "track": track,
            "size": size,
            "md5": md5,
            "sha1": sha1,
        }
        if (
            (size and not re.fullmatch("[0-9]{1,19}", size))
            or (md5 and not re.fullmatch("[0-9a-fA-F]{32}", md5))
            or (sha1 and not re.fullmatch("[0-9a-fA-F]{40}", sha1))
        ):
            row["issue"] = "Invalid size or reported digest."
        rows.append(row)
    return {"columns": list(columns), "rows": rows}
