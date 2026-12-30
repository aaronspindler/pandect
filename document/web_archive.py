"""Read bounded WARC framing, exposing only selected HTTP facts. No replay."""

import base64
import hashlib
import re
import zlib
from datetime import datetime
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import urlsplit

from core.parser_contract import MAX_BYTES, ParserFailure

MAX_RECORDS = 100
MAX_HEADER = 32 * 1024
# Retain only fields the inspector needs. Repeated Set-Cookie, Link and
# WARC-Concurrent-To headers, for example, never enter the preview.
FIELDS = {
    b"warc-type",
    b"warc-record-id",
    b"warc-date",
    b"warc-target-uri",
    b"warc-block-digest",
    b"warc-payload-digest",
    b"warc-truncated",
    b"warc-segment-number",
    b"content-type",
    b"content-length",
    b"date",
    b"last-modified",
    b"transfer-encoding",
    b"content-range",
}
MEDIA = {
    b"text/html",
    b"text/plain",
    b"text/css",
    b"text/xml",
    b"application/json",
    b"application/xhtml+xml",
    b"application/pdf",
    b"application/javascript",
    b"application/xml",
    b"image/jpeg",
    b"image/png",
    b"image/webp",
    b"image/gif",
}


def archive_format(filename):
    name = filename.casefold()
    if name.endswith(".wacz"):
        return "WACZ"
    if name.endswith((".warc", ".warc.gz")):
        return "WARC"
    return None


def _members(data):
    """Each gzip member must contain whole records. No paths are extracted."""
    if not data:
        raise ParserFailure("invalid_warc")
    if not data.startswith(b"\x1f\x8b"):
        yield {}, data
        return
    remaining = MAX_BYTES
    start = 0
    for member in range(1, MAX_RECORDS + 1):
        if start + 10 > len(data):
            raise ParserFailure("invalid_warc")
        flags = data[start + 3]
        if flags & 0x08:  # FNAME follows the optional FEXTRA bytes.
            name = start + 10
            if flags & 0x04:
                name += 2 + int.from_bytes(data[name : name + 2], "little")
            stop = data.find(b"\x00", name, name + 256)
            if stop < 0 or not re.fullmatch(rb"[\w-][\w. -]*", data[name:stop]):
                raise ParserFailure("invalid_warc")
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        block = inflater.decompress(data[start:], remaining + 1)
        remaining -= len(block)
        if remaining < 0:
            raise ParserFailure("warc_limit")
        if not inflater.eof or not block:
            raise ParserFailure("invalid_warc")
        end = len(data) - len(inflater.unused_data)
        yield {"member": member, "member_start": start, "member_end": end}, block
        if end == len(data):
            return
        start = end
    raise ParserFailure("warc_limit")


def _headers(data, start=0):
    end = data.find(b"\r\n\r\n", start, start + MAX_HEADER)
    if end == -1:
        raise ParserFailure("invalid_warc")
    section = data[start:end]
    if re.search(rb"(?<!\r)\n|\r(?!\n)", section):
        raise ParserFailure("invalid_warc")
    first, *lines = section.split(b"\r\n")
    fields = {}
    for line in lines:
        key, separator, value = line.partition(b":")
        key = key.lower()
        if not separator or not re.fullmatch(rb"[a-z0-9!#$%&'*+.^_|~-]+", key):
            raise ParserFailure("invalid_warc")
        if key in FIELDS:
            if key in fields:
                raise ParserFailure("invalid_warc")
            fields[key] = value.strip(b" \t")
    return first, fields, end + 4


def _length(value):
    if not re.fullmatch(rb"\d{1,9}", value):
        raise ParserFailure("invalid_warc")
    return int(value)


def _records(content):
    number = 0
    for member, data in _members(content):
        start = 0
        while start < len(data):
            number += 1
            if number > MAX_RECORDS:
                raise ParserFailure("warc_limit")
            version, fields, body = _headers(data, start)
            if version not in {b"WARC/1.0", b"WARC/1.1"}:
                raise ParserFailure("invalid_warc")
            end = body + _length(fields[b"content-length"])
            if data[end : end + 4] != b"\r\n\r\n":
                raise ParserFailure("invalid_warc")
            if fields[b"warc-type"] in {b"response", b"revisit"}:
                yield (
                    member
                    | {
                        "number": number,
                        "start": start,
                        "end": end + 4,
                        "version": version.decode("ascii"),
                    },
                    fields,
                    data[body:end],
                )
            start = end + 4


def _digest(label, data):
    if not label:
        return "Not supplied"
    if data is None:
        return "Not checked"
    algorithm, _, expected = label.lower().partition(b":")
    if algorithm == b"sha256":
        name = "SHA-256"
        actual = hashlib.sha256(data).digest()
    elif algorithm == b"sha1":
        name = "SHA-1"
        actual = hashlib.sha1(data, usedforsecurity=False).digest()
    else:
        return "Unsupported algorithm"
    encoded = base64.b32encode(actual)
    if (
        expected.upper() in {encoded, encoded.rstrip(b"=")}
        or expected == actual.hex().encode()
    ):
        return f"Verified · {name}"
    return f"Mismatch · {name}"


def _date(value):
    if not value:
        return ""
    try:
        text = value.decode("ascii")
        if format_datetime(parsedate_to_datetime(text), usegmt=True) == text:
            return text
    except ValueError, OverflowError:
        pass
    return "Unrecognized date"


def _site(value):
    # Only the hostname may leave the parser. Paths and queries can be private.
    try:
        url = urlsplit(value.strip(b"<>").decode("ascii"))
        if (
            url.scheme in {"http", "https"}
            and url.username is None
            and url.hostname
            and re.fullmatch(r"[a-z0-9.-]{1,253}", url.hostname)
        ):
            return url.hostname
    except ValueError:
        pass
    return ""


def _response(ref, fields, block):
    stamp = fields[b"warc-date"].decode("ascii")
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z", stamp):
        raise ParserFailure("invalid_warc")
    datetime.fromisoformat(stamp)
    identifier = fields[b"warc-record-id"]
    record = ref | {
        "captured": stamp,
        "site": _site(fields.get(b"warc-target-uri", b"")),
        "block_digest": _digest(fields.get(b"warc-block-digest"), block),
    }
    if re.fullmatch(
        rb"<urn:uuid:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}>", identifier, re.I
    ):
        record["identifier"] = identifier[1:-1].decode("ascii")
    payload = None
    if fields[b"warc-type"] == b"revisit":
        record["gap"] = "Revisit record. Its earlier payload was not retrieved."
    elif not block:
        record["gap"] = "Empty response. No HTTP headers or payload were captured."
    else:
        line, http, body = _headers(block)
        match = re.fullmatch(
            rb"HTTP/(?:1\.[01]|2(?:\.0)?) ([1-5]\d\d)(?: [^\r\n]*)?", line
        )
        if not match or not re.fullmatch(
            rb'application/http(?:\s*;\s*msgtype\s*=\s*(?:response|"response"))?',
            fields.get(b"content-type", b""),
            re.I,
        ):
            raise ParserFailure("unsupported_warc_response")
        status = int(match[1])
        media = http.get(b"content-type", b"").lower().partition(b";")[0].strip()
        size = len(block) - body
        record.update(
            status=status,
            media=media.decode("ascii") if media in MEDIA else "",
            date=_date(http.get(b"date")),
            modified=_date(http.get(b"last-modified")),
            size=size,
        )
        if (
            b"warc-truncated" in fields
            or b"warc-segment-number" in fields
            or b"content-range" in http
            or status == 206
            or (
                b"content-length" in http
                and _length(http[b"content-length"]) != size
                and status != 304
            )
        ):
            record["gap"] = "Partial response. The complete payload cannot be checked."
        elif b"transfer-encoding" in http:
            record["gap"] = "Transfer encoding present. The payload was not decoded."
        elif status in (204, 304) or status < 200 or not size:
            record["gap"] = "No response payload is available in this record."
        else:
            payload = block[body:]
            record["sha256"] = hashlib.sha256(payload).hexdigest()
    record["payload_digest"] = _digest(fields.get(b"warc-payload-digest"), payload)
    return record


def inspect_archive(content, number=None):
    """Validate every boundary before disclosing a single selected response."""
    try:
        records = list(_records(content))
        choices = [ref["number"] for ref, _, _ in records]
        result = {"status": "complete", "format": "WARC", "choices": choices}
        if number is None and len(records) == 1:
            number = choices[0]
        if number in choices:
            ref, fields, block = records[choices.index(number)]
            try:
                result["record"] = _response(ref, fields, block)
            except KeyError, ValueError, ParserFailure:
                if len(choices) == 1:
                    raise
                # Framing was valid. Let the reader choose a different response.
                return result | {"unreadable": number}
            result["duplicate_id"] = (
                sum(
                    entry.get(b"warc-record-id") == fields[b"warc-record-id"]
                    for _, entry, _ in records
                )
                > 1
            )
        elif number is not None:
            result["missing"] = True
        return result
    except KeyError, ValueError, zlib.error:
        raise ParserFailure("invalid_warc") from None
