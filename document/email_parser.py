"""Decode one retained email without opening links or attachments."""

import re
import sys
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser

from core.parser_contract import MAX_TEXT, ParserFailure

MAX_HEADER_BYTES = 64 * 1024
MAX_MIME_PARTS = 128
MAX_MIME_DEPTH = 12
HEADERS = ("From", "To", "Cc", "Bcc", "Date", "Subject", "Message-ID")
MESSAGE_FIELDS = {name.lower() for name in HEADERS} | {
    "sender",
    "user-agent",
    "x-mailer",
}
MIME_FIELDS = {
    "content-type",
    "content-disposition",
    "content-id",
    "content-description",
    "content-transfer-encoding",
    "content-location",
    "content-encoding",
}
HEADER_END = re.compile(rb"\r\n\r\n|\n\n|\r\r")


def is_email_filename(filename):
    return filename.lower().endswith(".eml")


class _EmailMessage(EmailMessage):
    @property
    def encoded_body(self):
        # Even get_payload(decode=False) may replace bytes using a declared
        # charset. Strict transfer decoding needs the unmodified ASCII payload.
        return self._payload

    def unclear_mime(self):
        return any(
            len(fields) > 1 or fields[0].defects
            for name in (
                "Content-Type",
                "Content-Disposition",
                "Content-Transfer-Encoding",
            )
            if (fields := self.get_all(name))
        )

    def is_attachment(self):
        # Never promote a named, ambiguous or compressed part to message text.
        return (
            self.unclear_mime()
            or self.get_content_disposition() not in (None, "inline")
            or self.get_filename() is not None
            or "Content-Encoding" in self
            or self.get("Content-Transfer-Encoding", "7bit").strip(" \t").lower()
            not in ("7bit", "8bit", "binary", "base64", "quoted-printable")
        )


class _HTMLText(HTMLParser):
    """Keep text nodes, with separators for common block elements."""

    OMIT = {"head", "script", "style", "template", "iframe", "object", "svg"}
    BREAK = {"address", "blockquote", "br", "div", "hr", "li", "p", "tr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.excluded = []
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag in self.OMIT:
            if len(self.excluded) >= MAX_MIME_DEPTH:
                raise ParserFailure("email_structure_limit")
            self.excluded.append(tag)
        elif tag in self.BREAK and not self.excluded:
            self.chunks.append("\n")

    def handle_endtag(self, tag):
        if self.excluded:
            if tag == self.excluded[-1]:
                self.excluded.pop()
        elif tag in self.BREAK:
            self.chunks.append("\n")

    def handle_data(self, data):
        if not self.excluded:
            self.chunks.append(data)


def inspect_parts(message):
    pending = [(message, (), False)]
    parts = defects = 0
    header_bytes = 0
    records = []
    while pending:
        part, path, excluded_by_parent = pending.pop()
        parts += 1
        if len(path) >= MAX_MIME_DEPTH:
            raise ParserFailure("email_structure_limit")
        if path and not excluded_by_parent:
            for key, value in part.raw_items():
                # Bound the input before escaping it. Charge ": " and one LF.
                if len(key) + len(value) > MAX_HEADER_BYTES:
                    raise ParserFailure("email_header_limit")
                header_bytes += len(key) + len(_header_text(value).encode()) + 3
                if header_bytes > MAX_HEADER_BYTES:
                    raise ParserFailure("email_header_limit")
        defects += len(part.defects)
        excluded = (
            excluded_by_parent
            or part.is_attachment()
            or part.get_content_maintype() == "message"
        )
        if not excluded_by_parent and (excluded or not part.is_multipart()):
            records.append((part, ".".join(map(str, path)) or "1"))
        for number, child in enumerate(part.iter_parts(), 1):
            if parts + len(pending) >= MAX_MIME_PARTS:
                raise ParserFailure("email_structure_limit")
            pending.append((child, (*path, number), excluded))
    records.reverse()  # The stack visits the last child first.
    return records, defects


def _safe_value(value, issues):
    if value and "\x00" in value:
        issues.add("Null characters in email metadata are escaped.")
        return value.replace("\x00", r"\x00")
    return value


def _header_text(value):
    # BytesParser supplies one character per byte, using surrogate escapes.
    raw = value.encode("ascii", "surrogateescape")
    return raw.decode(errors="backslashreplace").replace("\x00", r"\x00")


def _raw_headers(part, names, issues):
    fields = []
    seen = set()
    for key, value in part.raw_items():
        if key.lower() in names:
            if key.lower() in seen:
                issues.add(f"Repeated {key.title()} headers. Compare the raw values.")
            seen.add(key.lower())
            literal = _header_text(value)
            if len(literal.encode()) > len(value):
                issues.add("Null or invalid bytes in raw headers are escaped.")
            fields.append(f"{key}: {literal}")
    return "\n".join(fields)


def _manifest(message, records, body, preview):
    issues = set()
    names = MESSAGE_FIELDS | MIME_FIELDS
    if preview:
        names |= _IDENTITY.keys()
    headers = _raw_headers(message, names, issues)
    skipped = []
    for part, path in records:
        if part is body:
            continue
        if part.unclear_mime():
            issues.add("Unclear MIME fields. Compare the raw headers.")
            filename = content_type = disposition = None
        else:
            content_type = part.get_content_type() if "content-type" in part else None
            disposition = part.get_content_disposition()
            filename = part.get_filename()
            if filename and part.get_param("name", filename) != filename:
                issues.add("Conflicting file names. Compare the raw headers.")
                filename = None
        skipped.append(
            {
                "path": path,
                "filename": _safe_value(filename, issues),
                "type": _safe_value(content_type, issues),
                "disposition": _safe_value(disposition, issues),
                "headers": _raw_headers(part, MIME_FIELDS, issues)
                if part is not message
                else "",
            }
        )
    return {"headers": headers, "skipped": skipped}, sorted(issues)


def _text_body(part, html=None):
    payload = part.get_payload(decode=True)
    if payload is None:
        return "", False
    if len(payload) > MAX_TEXT:
        raise ParserFailure("extracted_text_limit")
    charset = part.get_content_charset() or "ascii"
    try:
        text = payload.decode(charset)
        clean_decode = True
    except LookupError, UnicodeError:
        text = payload.decode("utf-8", errors="replace")
        clean_decode = False
    if part.get_content_type() == "text/html":
        parser = html or _HTMLText()
        parser.feed(text)
        parser.close()
        text = "\n".join(
            line for row in "".join(parser.chunks).splitlines() if (line := row.strip())
        )
    return text, clean_decode


def read_email(content):
    boundary = HEADER_END.search(content, 0, MAX_HEADER_BYTES + 4)
    if boundary is None:
        if len(content) > MAX_HEADER_BYTES:
            raise ParserFailure("email_header_limit")
        return None
    if boundary.start() > MAX_HEADER_BYTES:
        raise ParserFailure("email_header_limit")
    try:
        message = BytesParser(
            policy=policy.default.clone(message_factory=_EmailMessage)
        ).parsebytes(content)
    except RecursionError:
        raise ParserFailure("email_structure_limit") from None

    return message if any(name in message for name in HEADERS) else None


def parse_email(content, *, inventory_only=False, travel=False, preview=False):
    message = read_email(content)
    if message is None:
        return {"status": "unsupported", "reason": "email_headers_missing"}
    records, defects = inspect_parts(message)
    body = message.get_body(preferencelist=("plain", "html"))
    manifest, coverage = _manifest(message, records, body, preview)
    if inventory_only:
        # A cited part stays reviewable even when the body exceeds the text limit.
        return {"status": "complete", "format": "Email", "email_manifest": manifest}

    headers = []
    header_defects = False
    for name in HEADERS:
        fields = message.get_all(name, [])
        for field in fields:
            header_defects |= bool(field.defects)
            headers.append(f"{name}: {' '.join(str(field).split())}")
    skipped = len(manifest["skipped"])
    body_format = "Unavailable"
    html = None
    body_text, clean_decode = "", False
    if travel and body and body.get_content_type() == "text/html":
        from document.travel_parser import ReservationHTML

        html = ReservationHTML()
    text = "\n".join(headers)
    if body is not None:
        before_decode = len(body.defects)
        body_text, clean_decode = _text_body(body, html)
        defects += len(body.defects) - before_decode
        if body.get_content_type() == "text/html":
            body_format = "Text extracted from HTML"
            coverage.append("HTML converted to text. Compare with the original.")
        else:
            body_format = "Plain text"
        if not clean_decode:
            coverage.append("Body encoding could not be decoded as declared.")
        if body_text.strip():
            text = f"{text}\n\n{body_text}"
        else:
            coverage.append("No readable message body found.")
    else:
        coverage.append("No supported message body found.")
    if skipped:
        coverage.append(f"MIME parts skipped (attachments or other bodies): {skipped}.")
    if header_defects or defects:
        coverage.append("The email has header or MIME decoding problems.")
    if "\x00" in text:
        text = text.replace("\x00", "\ufffd")
        coverage.append("Null characters were replaced in decoded text.")
    if len(text.encode("utf-8")) > MAX_TEXT:
        raise ParserFailure("extracted_text_limit")
    result = {
        "status": "complete",
        "format": "Email",
        "version": f"Python {sys.version_info.major}.{sys.version_info.minor} email",
        "text": text,
        "body_format": body_format,
        "email_manifest": manifest,
        "partial": bool(coverage),
        "coverage": " ".join(coverage) or "Listed headers and plain-text body decoded.",
    }
    if travel:
        from document.travel_parser import extract

        path = next((path for record, path in records if body is record), None)
        result["travel"] = extract(
            message,
            body_text,
            path,
            html,
            reliable=clean_decode and not defects and "\x00" not in body_text,
            skipped=skipped,
        )
    return result


# Check just the top-level physical lines. Do not look for identifiers in the
# subject, quoted messages, attached originals, address fields or MIME bodies.
_IDENTITY = {
    "message-id": "Message-ID",
    "in-reply-to": "In-Reply-To",
    "references": "References",
}
_ATOM = rb"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+"
_DOT_ATOM = _ATOM + rb"(?:\." + _ATOM + rb")*"
_MESSAGE_ID = re.compile(rb"<" + _DOT_ATOM + rb"@" + _DOT_ATOM + rb">")
_MAX_IDS = 16


def _identifiers(value):
    """RFC 5322 §3.6.4, conservative dot-atoms with folding whitespace only."""
    data = value.strip(b" \t\r\n")
    ids = []
    while data:
        match = _MESSAGE_ID.match(data)
        if not match or match.end() > 254 or len(ids) == _MAX_IDS:
            return []
        ids.append(match[0].decode("ascii"))
        data = data[match.end() :].lstrip(b" \t\r\n")
    return ids


def reference_headers(content):
    boundary = HEADER_END.search(content, 0, MAX_HEADER_BYTES + 4)
    if boundary is None or boundary.start() > MAX_HEADER_BYTES:
        return {"fields": [], "issues": ["Missing or oversized header block."]}
    lines = content[: boundary.start()].splitlines(keepends=True)
    fields = []
    index = 0
    while index < len(lines):
        start = index
        index += 1
        while index < len(lines) and lines[index].startswith((b" ", b"\t")):
            index += 1
        key, colon, _ = lines[start].partition(b":")
        if not colon or not re.fullmatch(rb"[!-9;-~]+", key):
            return {"fields": [], "issues": ["Malformed header block."]}
        name = _IDENTITY.get(key.decode("ascii").lower())
        if not name:
            continue
        raw = b"".join(lines[start:index]).rstrip(b"\r\n")
        if len(raw) > 1024 or len(fields) >= 8:
            return {"fields": [], "issues": ["Identifier header limit reached."]}
        ids = _identifiers(raw[len(key) + 1 :])
        fields.append(
            {
                "header": name,
                "line_start": start + 1,
                "line_end": index,
                "raw_header": raw.decode("ascii", "backslashreplace").replace(
                    "\0", r"\x00"
                ),
                "ids": ids,
            }
        )
    issues = []
    for name in _IDENTITY.values():
        matches = [field for field in fields if field["header"] == name]
        if name == "Message-ID" and not matches:
            issues.append("Missing Message-ID.")
        elif len(matches) > 1:
            issues.append(f"Repeated {name} fields.")
            for field in matches:
                field["ids"] = []
        elif matches:
            ids = matches[0]["ids"]
            if not ids or (name == "Message-ID" and len(ids) != 1):
                issues.append(f"Unsupported or malformed {name}.")
                matches[0]["ids"] = []
    return {"fields": fields, "issues": issues}
