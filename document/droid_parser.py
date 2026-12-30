"""Read bounded, one-row-per-file DROID exports in the isolated parser."""

import csv
import io
from itertools import batched

from core.parser_contract import ParserFailure

MAX_REPORT = 512 * 1024
MAX_ROWS = 128
MAX_FORMATS = 4
PREFIX = (
    "ID",
    "PARENT_ID",
    "URI",
    "FILE_PATH",
    "NAME",
    "METHOD",
    "STATUS",
    "SIZE",
    "TYPE",
    "EXT",
    "LAST_MODIFIED",
    "EXTENSION_MISMATCH",
)
HASHES = {"HASH", "MD5_HASH", "SHA1_HASH", "SHA256_HASH", "SHA512_HASH"}
FORMAT = ("PUID", "MIME_TYPE", "FORMAT_NAME", "FORMAT_VERSION")
FORMAT_LABELS = ("PUID", "MIME type", "Format", "Version")


def parse(operation, content, options):
    if len(content) > MAX_REPORT:
        raise ParserFailure("input_limit")
    reader = csv.reader(
        io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True
    )
    header = next(reader)
    # A supplier can append its own signature-set claim. Stock exports omit it.
    version = header[-1:] == ["SIGNATURE_VERSION"]
    if version:
        header.pop()
    if (
        tuple(header[:12]) != PREFIX
        or len(header) < 18
        or header[12] not in HASHES
        or header[13] != "FORMAT_COUNT"
    ):
        raise ParserFailure("malformed_input")
    columns = (len(header) - 14) // 4
    if not 1 <= columns <= MAX_FORMATS or header[14:] != [
        f"{name}{i or ''}" for i in range(columns) for name in FORMAT
    ]:
        raise ParserFailure("malformed_input")

    rows = []
    for line, fields in enumerate(reader, 2):
        if line > MAX_ROWS + 1:
            raise ParserFailure("input_limit")
        if line != reader.line_num or len(fields) < 14 + version:
            raise ParserFailure("malformed_input")
        signature = fields.pop() if version else ""
        # A batch with no identifications can omit all per-format cells.
        if len(fields) != len(header) and not (
            len(fields) == 14 and fields[13] in ("", "0")
        ):
            raise ParserFailure("malformed_input")
        # Drop paths and dates before returning anything to the worker.
        if any(
            len(value) > 160 or (value and not value.isprintable())
            for value in [fields[0], *fields[4:10], *fields[11:], signature]
        ):
            raise ParserFailure("malformed_input")
        formats = [
            dict(zip(FORMAT_LABELS, candidate, strict=True))
            for candidate in batched(fields[14:], 4, strict=True)
            if any(candidate)
        ]
        rows.append(
            {
                "line": line,
                "id": fields[0],
                "name": fields[4],
                "method": fields[5],
                "status": fields[6],
                "size": fields[7],
                "type": fields[8],
                "extension": fields[9],
                "mismatch": fields[11],
                "hash": fields[12],
                "count": fields[13],
                "formats": formats,
                "signature": signature,
            }
        )
    return {"hash_column": header[12], "rows": rows}
