"""Isolated MIME comparison. Return metadata and digests, never attachment bytes."""

import base64
import binascii
import hashlib
import re
import sys

from core.parser_contract import ParserFailure
from document.email_parser import inspect_parts, read_email

MAX_ATTACHMENT = 4 * 1024 * 1024
MAX_ENCODED = 4 * ((MAX_ATTACHMENT + 2) // 3)
VERSION = (
    f"Python {sys.version_info.major}.{sys.version_info.minor} email · strict Base64 v1"
)
DIRECTION = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
TOO_LARGE = "Decoded attachment exceeds 4 MiB."
INVALID = "Invalid or noncanonical Base64 payload."


def visible_name(value):
    return DIRECTION.sub(lambda match: f"\\u{ord(match.group()):04x}", value).replace(
        "\x00", r"\x00"
    )


def _digest(payload):
    if not payload.strip("\r\n"):
        return {"reason": "The attachment is empty."}
    if not payload.isascii():
        return {"reason": INVALID}
    # MIME line wrapping is allowed. Never silently discard other characters.
    lines = payload.replace("\r\n", "\n").removesuffix("\n").split("\n")
    if any(not line or len(line) > 76 for line in lines):
        return {"reason": INVALID}
    encoded = "".join(lines).encode("ascii")
    if len(encoded) > MAX_ENCODED:
        return {"reason": TOO_LARGE}
    try:
        data = base64.b64decode(encoded, validate=True)
    except binascii.Error:
        return {"reason": INVALID}
    if not data or base64.b64encode(data) != encoded:
        return {"reason": INVALID}
    if len(data) > MAX_ATTACHMENT:
        return {"reason": TOO_LARGE}
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _inspect(message, part, path):
    row = {"path": path}
    if part.unclear_mime():
        return row | {"reason": "The MIME headers are ambiguous or malformed."}
    name = part.get_filename()
    if name:
        row["filename"] = visible_name(name)
        warnings = []
        if DIRECTION.search(name):
            warnings.append("Text direction controls are escaped.")
        if re.search(r"\.[^.\\/]+\.[^.\\/]+$", name):
            warnings.append("Multiple extensions can disguise a file type.")
        if warnings:
            row["warning"] = " ".join(warnings)
    if "Content-Type" in part:
        row["type"] = part.get_content_type()
    if "Content-Transfer-Encoding" in part:
        row["encoding"] = part["Content-Transfer-Encoding"].strip(" \t").lower()
    if message.defects or part.defects:
        return row | {"reason": "The MIME structure is damaged."}
    if part.is_multipart() or part.get_content_maintype() in {"multipart", "message"}:
        return row | {"reason": "An attached message or container is not opened."}
    if "." in path or (
        part is not message and message.get_content_type() != "multipart/mixed"
    ):
        return row | {"reason": "This part is nested inside an unsupported container."}
    if "Content-Encoding" in part or "Content-Encoding" in message:
        return row | {"reason": "The part or message may be compressed."}
    if part.get_content_disposition() != "attachment":
        return row | {"reason": "No explicit attachment disposition."}
    if not name or "type" not in row:
        return row | {"reason": "Missing file name or content type."}
    if part.get_param("name", name) != name:
        return row | {"reason": "The reported file names conflict."}
    if row.get("encoding") != "base64":
        return row | {
            "reason": "The transfer encoding is missing or differs from Base64."
        }
    return row | _digest(part.encoded_body)


def parse(operation, content, options):
    result = {"version": VERSION, "parts": []}
    try:
        message = read_email(content)
        if message is None:
            return result | {"reason": "No recognizable email headers."}
        records, _ = inspect_parts(message)
    except ParserFailure as error:
        if str(error) == "email_header_limit":
            return result | {"reason": "The email exceeds the 64 KiB header limit."}
        if str(error) == "email_structure_limit":
            return result | {"reason": "The email exceeds 128 MIME parts or 12 levels."}
        raise
    body = message.get_body(preferencelist=("plain", "html"))
    result["parts"] = [
        _inspect(message, part, path) for part, path in records if part is not body
    ]
    if not result["parts"] and message.defects:
        result["reason"] = "The MIME structure is damaged."
    return result
