"""Read bounded Instagram message pages without resolving any external resources."""

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

PARSER_VERSION = "instagram-json-1"
MAX_PAGE_BYTES = 16 * 1024 * 1024
MAX_THREAD_BYTES = 64 * 1024 * 1024
MAX_PAGES = 64
MAX_MESSAGES = 50_000
MAX_ATTACHMENTS = 25_000
MAX_PARTS = 512
MAX_LABELS = 100
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_PATH_BYTES = 1024
MAX_JSON_DEPTH = 48
MAX_JSON_TOKENS = 1_000_000

_PAGE_FILE = re.compile(r"message_([1-9][0-9]{0,5})\.json\Z")
_COLLECTIONS = {"inbox", "archived_threads", "message_requests", "filtered_threads"}
_PREFIXES = {(), ("messages",), ("your_instagram_activity", "messages")}
_MEDIA = {"photos": "image", "videos": "video"}
_UNSUPPORTED = ("audio_files", "gifs", "files", "sticker")
_ENCODED_PATH_SYNTAX = re.compile(r"%(?:00|2e|2f|3a|5c)", re.IGNORECASE)
_MOJIBAKE = re.compile(
    r"[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}"
)
_JSON_SYNTAX = re.compile(r'["\\{}\[\],]')
_WHITESPACE = re.compile(r"[ \t\r\n]*")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class InstagramImportError(ValueError):
    """An export page or supported path could not be interpreted safely."""


@dataclass(frozen=True, slots=True)
class InstagramAttachment:
    part: int
    kind: str
    path: str
    uri: str
    issue: str = ""
    pointer: str = ""


@dataclass(frozen=True, slots=True)
class InstagramMessage:
    source_row: int
    sender: str
    occurred_at: datetime | None
    timestamp_ms: int | None
    text: str
    attachments: tuple[InstagramAttachment, ...]
    issue: str = ""
    time_issue: str = ""
    text_repaired: bool = False

    @property
    def pointer(self):
        return f"/messages/{self.source_row - 1}"


@dataclass(frozen=True, slots=True)
class InstagramPage:
    path: str
    number: int
    thread_path: str
    title: str
    participants: tuple[str, ...]
    messages: tuple[InstagramMessage, ...]
    size_bytes: int
    warnings: tuple[str, ...] = ()


def _safe_string(value, max_bytes):
    if not isinstance(value, str) or len(value) > max_bytes or "\0" in value:
        return False
    try:
        return len(value.encode("utf-8")) <= max_bytes
    except UnicodeError:
        return False


def _path_parts(value):
    if (
        not _safe_string(value, MAX_PATH_BYTES)
        or value != value.strip()
        or _ENCODED_PATH_SYNTAX.search(value)
        or any(c in "\\:?#" or ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise InstagramImportError("Use an unmodified relative path from the export.")
    parts = tuple(value.split("/"))
    if len(parts) > 16 or any(part in {"", ".", ".."} for part in parts):
        raise InstagramImportError("Use an unmodified relative path from the export.")
    return parts


def _thread_parts(parts):
    if len(parts) < 2 or parts[:-2] not in _PREFIXES or parts[-2] not in _COLLECTIONS:
        raise InstagramImportError("This Instagram conversation folder is unsupported.")
    return parts[-2:]


def instagram_page_path(path):
    """Validate the picker-relative path before a JSON page is staged."""
    parts = _path_parts(path)
    if not _PAGE_FILE.fullmatch(parts[-1]):
        raise InstagramImportError("Choose a numbered Instagram message JSON page.")
    # A picker opened inside the export can elide any leading directory.
    if len(parts) > 2:
        _thread_parts(parts[:-1])
    return path


def _validate_parent(parent, reported_thread):
    if not parent:
        return
    if len(parent) == 1 and parent[0] == reported_thread[-1]:
        return
    if len(parent) > 1 and _thread_parts(parent) == reported_thread:
        return
    raise InstagramImportError("The JSON page belongs to a different conversation.")


def _attachment_path(uri, kind, parent, reported_thread):
    parts = _path_parts(uri)
    directory = "photos" if kind == "image" else "videos"
    if len(parts) > 1 and parts[0] == directory:
        relative = parts
    else:
        # Locate the directory only after consuming an exact known thread path.
        for prefix in _PREFIXES:
            expected = (*prefix, *reported_thread, directory)
            if len(parts) > len(expected) and parts[: len(expected)] == expected:
                relative = parts[len(expected) - 1 :]
                break
        else:
            raise InstagramImportError(
                "The attachment does not identify a file in this conversation."
            )
    if len(relative[-1]) > 255:
        raise InstagramImportError("The attachment filename is too long.")
    path = "/".join((*parent, *relative))
    _path_parts(path)
    return path


def _reject_constant(_token):
    raise InstagramImportError("The export contains an invalid JSON value.")


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise InstagramImportError("The export contains an ambiguous JSON object.")
        result[key] = value
    return result


def _decode(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_PAGE_BYTES:
        raise InstagramImportError("The Instagram message page exceeds its size limit.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise InstagramImportError("The message page must use UTF-8 JSON.") from None
    _check_json_shape(text)
    return text


def _check_json_shape(text):
    # Bound object amplification and nesting before the JSON decoder allocates
    # the full structure. Only count punctuation outside quoted strings.
    quoted = False
    escaped_index = -1
    tokens = depth = 0
    for match in _JSON_SYNTAX.finditer(text):
        index = match.start()
        if index == escaped_index:
            continue
        char = match.group()
        if quoted:
            if char == "\\":
                escaped_index = index + 1
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            tokens += 1
        elif char in "]}":
            depth -= 1
        else:
            tokens += 1
        if depth > MAX_JSON_DEPTH or tokens > MAX_JSON_TOKENS:
            raise InstagramImportError(
                "The JSON structure exceeds its complexity limit."
            )


def _document(raw):
    try:
        result = json.loads(
            _decode(raw),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except InstagramImportError:
        raise
    except RecursionError, ValueError:
        raise InstagramImportError("The message page is not valid JSON.") from None
    if not isinstance(result, dict) or not isinstance(result.get("messages"), list):
        raise InstagramImportError("The JSON page does not contain Instagram messages.")
    return result


def _label(value):
    if _safe_string(value, 1020) and len(value) <= 255 and value.strip():
        return value
    return ""


def _participants(document):
    entries = document.get("participants")
    if not isinstance(entries, list) or len(entries) > MAX_LABELS:
        raise InstagramImportError(
            "The Instagram participant list is missing or too large."
        )
    labels = tuple(
        _label(entry.get("name")) if isinstance(entry, dict) else ""
        for entry in entries
    )
    warnings = ()
    if not all(labels):
        warnings = ("Some reported participants have no usable name.",)
    return tuple(label for label in labels if label), warnings


def repair_instagram_text(text):
    """Repair recognizable UTF-8-as-Latin-1 fragments for display only."""

    def repair(match):
        part = match.group()
        # Leave plausible native Latin-1 characters alone unless the sequence
        # carries a common encoding marker or a C1 control continuation byte.
        if part[0] not in "ÂÃ" and not any("\x80" <= c <= "\x9f" for c in part[1:]):
            return part
        try:
            return part.encode("latin-1").decode("utf-8")
        except UnicodeError:
            return part

    return _MOJIBAKE.sub(repair, text)


def _attachment_values(row, field):
    if field not in row or row[field] is None:
        return ()
    value = row[field]
    return value if isinstance(value, list) else (value,)


def _attachments(source_row, row, parent, thread):
    attachments = []
    for field in (*_MEDIA, *_UNSUPPORTED):
        kind = _MEDIA.get(field, "unsupported")
        values = _attachment_values(row, field)
        if len(attachments) + len(values) > MAX_PARTS:
            raise InstagramImportError("One message lists too many attachments.")
        for index, value in enumerate(values):
            uri = value.get("uri") if isinstance(value, dict) else ""
            uri = uri if _safe_string(uri, MAX_PATH_BYTES) else ""
            part = len(attachments) + 1
            pointer = f"/messages/{source_row - 1}/{field}"
            if isinstance(row[field], list):
                pointer += f"/{index}"
            if kind == "unsupported":
                attachments.append(
                    InstagramAttachment(
                        part, kind, "", uri, "Unsupported attachment type.", pointer
                    )
                )
                continue
            try:
                path = _attachment_path(uri, kind, parent, thread)
            except InstagramImportError as exc:
                attachments.append(
                    InstagramAttachment(part, kind, "", uri, str(exc), pointer)
                )
            else:
                attachments.append(
                    InstagramAttachment(part, kind, path, uri, pointer=pointer)
                )
    return tuple(attachments)


def _time(value):
    if type(value) is int:
        try:
            return _EPOCH + timedelta(milliseconds=value), value, ""
        except OverflowError, ValueError:
            pass
    return None, None, "The export does not give a usable message time."


def _message(source_row, row, parent, thread, label_counts):
    if not isinstance(row, dict):
        return InstagramMessage(
            source_row, "", None, None, "", (), "The entry is not a message object."
        )
    sender = _label(row.get("sender_name"))
    occurred_at, milliseconds, time_issue = _time(row.get("timestamp_ms"))
    raw_text = row.get("content")
    if raw_text is None:
        raw_text = ""
    text_valid = _safe_string(raw_text, MAX_MESSAGE_BYTES)
    text = repair_instagram_text(raw_text) if text_valid else ""
    attachments = _attachments(source_row, row, parent, thread)
    issue = ""
    if not sender:
        issue = "The export does not identify a usable sender."
    elif label_counts[sender] > 1:
        issue = "More than one reported participant has this sender name."
    elif not text_valid:
        issue = "The message text is invalid or exceeds the size limit."
    elif not text and not any(attachment.path for attachment in attachments):
        issue = "The entry has no message text or supported local attachment."
    return InstagramMessage(
        source_row,
        sender,
        occurred_at,
        milliseconds,
        text,
        attachments,
        issue,
        time_issue,
        text != raw_text and text_valid,
    )


def parse_instagram_page(raw, path):
    """Interpret one export page. The caller retains its exact original bytes."""
    parent = _path_parts(instagram_page_path(path))[:-1]
    number = int(_PAGE_FILE.fullmatch(path.rsplit("/", 1)[-1])[1])
    document = _document(raw)
    thread_path = document.get("thread_path")
    thread = _thread_parts(_path_parts(thread_path))
    _validate_parent(parent, thread)
    participants, warnings = _participants(document)
    label_counts = Counter(participants)
    if len(document["messages"]) > MAX_MESSAGES:
        raise InstagramImportError("The Instagram message page has too many entries.")
    messages = []
    attachments = 0
    for number_in_source, row in enumerate(document["messages"], start=1):
        message = _message(number_in_source, row, parent, thread, label_counts)
        messages.append(message)
        attachments += len(message.attachments)
        if attachments > MAX_ATTACHMENTS:
            raise InstagramImportError(
                "The Instagram message page has too many attachments."
            )
    return InstagramPage(
        path=path,
        number=number,
        thread_path=thread_path,
        title=_label(document.get("title")) or "Instagram conversation",
        participants=participants,
        messages=tuple(messages),
        size_bytes=len(raw),
        warnings=warnings,
    )


def validate_instagram_pages(pages):
    """Verify one selected conversation and return pages in numeric order."""
    if not pages or len(pages) > MAX_PAGES:
        raise InstagramImportError("The review has no pages or exceeds the page limit.")
    pages = tuple(sorted(pages, key=lambda page: page.number))
    first = pages[0]
    if any(
        page.thread_path != first.thread_path
        or page.path.rpartition("/")[0] != first.path.rpartition("/")[0]
        for page in pages
    ):
        raise InstagramImportError("Select pages from one Instagram conversation.")
    if len({page.number for page in pages}) != len(pages):
        raise InstagramImportError(
            "The review contains duplicate message page numbers."
        )
    if sum(page.size_bytes for page in pages) > MAX_THREAD_BYTES:
        raise InstagramImportError("The conversation exceeds the JSON size limit.")
    if sum(len(page.messages) for page in pages) > MAX_MESSAGES:
        raise InstagramImportError("The conversation has too many message entries.")
    if (
        sum(len(row.attachments) for page in pages for row in page.messages)
        > MAX_ATTACHMENTS
    ):
        raise InstagramImportError("The conversation has too many attachments.")
    labels = {label for page in pages for label in page.participants}
    labels.update(row.sender for page in pages for row in page.messages if row.sender)
    if len(labels) > MAX_LABELS:
        raise InstagramImportError("The conversation has too many participant names.")
    return pages


def instagram_page_gaps(numbers):
    """Return inclusive missing ranges through the highest selected page number."""
    previous = 0
    gaps = []
    for number in sorted(set(numbers)):
        if number > previous + 1:
            gaps.append((previous + 1, number - 1))
        previous = number
    return tuple(gaps)


def instagram_source_row(raw, source_row):
    """Extract a lexical JSON value, keeping its original spacing and escapes."""
    if type(source_row) is not int or not 1 <= source_row <= MAX_MESSAGES:
        raise InstagramImportError("The source row is unavailable.")
    text = _decode(raw)
    decoder = json.JSONDecoder(
        object_pairs_hook=_unique_object, parse_constant=_reject_constant
    )

    def skip_whitespace(index):
        return _WHITESPACE.match(text, index).end()

    def consume(index, token):
        index = skip_whitespace(index)
        if not text.startswith(token, index):
            raise InstagramImportError("The source row is unavailable.")
        return skip_whitespace(index + len(token))

    try:
        index = consume(0, "{")
        while True:
            key, end = decoder.raw_decode(text, index)
            index = consume(end, ":")
            if key == "messages":
                break
            _, end = decoder.raw_decode(text, index)
            index = consume(end, ",")
        index = consume(index, "[")
        for ordinal in range(1, source_row + 1):
            _, end = decoder.raw_decode(text, index)
            if ordinal == source_row:
                return text[index:end]
            index = consume(end, ",")
    except InstagramImportError:
        raise
    except RecursionError, ValueError:
        raise InstagramImportError("The source row is unavailable.") from None
