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


def _inspect_parts(message):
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


def _manifest(message, records, body):
    issues = set()
    headers = _raw_headers(message, MESSAGE_FIELDS | MIME_FIELDS, issues)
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


def parse_email(content, *, travel=False):
    boundary = HEADER_END.search(content, 0, MAX_HEADER_BYTES + 4)
    if boundary is None:
        if len(content) > MAX_HEADER_BYTES:
            raise ParserFailure("email_header_limit")
        return {"status": "unsupported", "reason": "email_headers_missing"}
    if boundary.start() > MAX_HEADER_BYTES:
        raise ParserFailure("email_header_limit")
    try:
        message = BytesParser(
            policy=policy.default.clone(message_factory=_EmailMessage)
        ).parsebytes(content)
    except RecursionError:
        raise ParserFailure("email_structure_limit") from None

    headers = []
    header_defects = False
    for name in HEADERS:
        fields = message.get_all(name, [])
        for field in fields:
            header_defects |= bool(field.defects)
            headers.append(f"{name}: {' '.join(str(field).split())}")
    if not headers:
        return {"status": "unsupported", "reason": "email_headers_missing"}

    records, defects = _inspect_parts(message)
    body = message.get_body(preferencelist=("plain", "html"))
    manifest, coverage = _manifest(message, records, body)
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
