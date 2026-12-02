"""Read one conversation from an iMessage HTML export without rendering its markup."""

import codecs
import re
from collections import deque
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlsplit
from xml.etree.ElementTree import TreeBuilder

from core.analysis.errors import AnalysisError
from phone.message_csv import canonical_message_uuid

CHUNK_BYTES = 64 * 1024
MAX_MESSAGE_CHARS = 2 * 1024 * 1024
MAX_TAGS = 16384
MAX_DEPTH = 96
MAX_PATH_BYTES = 1024
MAX_PARTS = 512
VOID = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)
IMAGE_SUFFIXES = {
    "avif",
    "bmp",
    "dng",
    "gif",
    "heic",
    "heif",
    "jpeg",
    "jpg",
    "png",
    "tif",
    "tiff",
    "webp",
}
MEDIA_SUFFIXES = {
    "audio": frozenset("aac aif aiff amr caf flac m4a mp3 ogg opus wav".split()),
    "video": frozenset("3g2 3gp m4v mkv mov mp4 webm".split()),
}
UNSUPPORTED = "No supported message content in this HTML entry."
AMBIGUOUS = "The HTML entry has an ambiguous sender or direction."
LOCATION = "Location notification without an authored message."
MISSING_IMAGE = "Attachment unavailable in the HTML export."


def _has(node, css):
    return css in node.get("class", "").split()


def _text(node):
    """Read visible inline text, retaining whitespace and explicit line breaks."""
    parts = [node.text or ""]
    for child in node:
        if child.tag == "br":
            parts.append("\n")
        elif child.tag not in {"script", "style", "template", "img"}:
            parts.append(_text(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _message_guid(href):
    try:
        url = urlsplit(href)
        if url.scheme != "sms":
            return ""
        values = parse_qs(url.query, max_num_fields=8).get("message-guid", [])
        if len(values) == 1 and canonical_message_uuid(values[0]):
            return values[0]
    except ValueError:
        pass
    return ""


def _suffix(path):
    name = path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _attachment_path(src, kind):
    """Resolve only a file within the export's selected attachments directory."""
    if not src or src != src.strip() or any(ord(c) < 32 or ord(c) == 127 for c in src):
        return ""
    try:
        url = urlsplit(src)
        if url.scheme or url.netloc or url.query or url.fragment:
            return ""
        # Decode each component independently. Escaped separators never create
        # a new directory boundary.
        components = [unquote(p, errors="strict") for p in url.path.split("/")]
    except UnicodeError, ValueError:
        return ""
    if components[:1] == ["."]:
        components.pop(0)
    if len(components) < 2 or components[0] != "attachments":
        return ""
    for part in components[1:]:
        if (
            part in {"", ".", ".."}
            or any(
                char in "/\\:" or ord(char) < 32 or ord(char) == 127 for char in part
            )
            or re.search(r"%[\da-fA-F]{2}", part)
        ):
            return ""
    path = "/".join(components[1:])
    if len(path.encode("utf-8")) > MAX_PATH_BYTES:
        return ""
    suffix = _suffix(path)
    if kind in MEDIA_SUFFIXES:
        return path if suffix in MEDIA_SUFFIXES[kind] else ""
    if "." in components[-1] and suffix not in IMAGE_SUFFIXES:
        return ""
    return path


def _timestamp(stamp):
    # These exports use English month abbreviations independently of server locale.
    month_names = "jan feb mar apr may jun jul aug sep oct nov dec".split()
    match = re.fullmatch(
        r"([A-Za-z]{3}) (\d{1,2}), (\d{4})\s+(\d{1,2}):(\d{2}):(\d{2}) (AM|PM)",
        stamp.strip(),
        re.IGNORECASE,
    )
    if match:
        month, day, year, hour, minute, second, am_pm = match.groups()
        if 1 <= int(hour) <= 12:
            try:
                return datetime(
                    int(year),
                    month_names.index(month.lower()) + 1,
                    int(day),
                    int(hour) % 12 + (12 if am_pm.upper() == "PM" else 0),
                    int(minute),
                    int(second),
                ).isoformat(sep=" ")
            except ValueError:
                pass
    # Leave malformed values visible for ordinary import date validation.
    return stamp


def _header(container, raw):
    # Some exporter versions wrap the header in a paragraph, others leave its
    # spans directly inside the direction container.
    header = [
        node
        for child in container
        for node in (list(child) if child.tag == "p" else [child])
    ]
    fields = set()
    for node in header:
        if node.tag != "span":
            continue
        for field in ("timestamp", "sender"):
            if _has(node, field):
                if field in fields:
                    return False
                fields.add(field)
        if _has(node, "timestamp"):
            link = node.find("a")
            stamp = _text(link) if link is not None else _text(node)
            raw["HTML timestamp"] = stamp
            raw["Message Date"] = _timestamp(stamp)
            if link is not None:
                raw["Message ID"] = _message_guid(link.get("href", ""))
                raw["HTML receipt"] = (link.tail or "").strip()
        elif _has(node, "sender"):
            raw["Sender Name"] = _text(node).strip()
            # This export identifies speakers by their displayed labels. The
            # case investigator confirms the corresponding people at review.
            raw["Sender ID"] = raw["Sender Name"]
        elif _has(node, "reply_anchor"):
            link = node.find("a")
            if link is not None and link.get("href", "").startswith("#"):
                # This points to the mirrored *reply itself*, not its parent.
                raw["HTML reply anchor"] = link.get("href")[:255]
    return True


def _media(raw, ordinal, kind, *, path="", marker=""):
    assets = raw["HTML attachments"]
    if len(assets) >= MAX_PARTS:
        raise AnalysisError("imessage_import_limit")
    if kind == "unavailable":
        prefix = "Unable to locate attachment:"
        name = marker.removeprefix(prefix).strip() if marker.startswith(prefix) else ""
    else:
        name = path.rpartition("/")[2]
        if not path and kind not in MEDIA_SUFFIXES:
            kind = "unavailable"
    occurrence = len(assets) + 1
    assets.append(
        {
            "part": occurrence,
            "source_part": ordinal,
            "kind": kind,
            "path": path,
            "name": name[:255],
        }
    )
    raw["HTML parts"].append({"part": ordinal, "kind": kind, "attachment": occurrence})


def _embedded_media(raw, node, ordinal):
    # Exporters include the video path twice as browser fallbacks and sometimes
    # wrap the audio tag beside a source transcription. Each player is one part.
    candidates = node.findall("audio") if node.tag == "div" else (node,)
    for player in candidates:
        if player.tag in MEDIA_SUFFIXES:
            kind = player.tag
            sources = [player.get("src", "")]
            sources.extend(source.get("src", "") for source in player.findall("source"))
            path = next(
                (
                    path
                    for source in sources
                    if (path := _attachment_path(source, kind))
                ),
                "",
            )
            _media(raw, ordinal, kind, path=path)
        elif player.tag == "a":
            href = player.get("href", "")
            for kind, suffixes in MEDIA_SUFFIXES.items():
                if _suffix(unquote(href)) in suffixes:
                    _media(raw, ordinal, kind, path=_attachment_path(href, kind))
                    break


def _read_part(raw, node, ordinal, bubbles, *, include_media):
    for child in node:
        if child.tag == "span" and _has(child, "bubble"):
            text = _text(child)
            if text:
                bubbles.append(text)
                raw["HTML parts"].append(
                    {"part": ordinal, "kind": "text", "bubble": len(bubbles)}
                )
            for image in child.findall("img"):
                if _has(image, "inline_sticker"):
                    _media(
                        raw,
                        ordinal,
                        "sticker",
                        path=_attachment_path(image.get("src", ""), "sticker"),
                    )
        elif child.tag == "span" and _has(child, "attachment_error"):
            _media(raw, ordinal, "unavailable", marker=_text(child).strip())
        elif child.tag == "div" and (
            _has(child, "attachment") or _has(child, "sticker")
        ):
            kind = "sticker" if _has(child, "sticker") else "photo"
            for attachment in child:
                if attachment.tag == "img":
                    _media(
                        raw,
                        ordinal,
                        kind,
                        path=_attachment_path(attachment.get("src", ""), kind),
                    )
                elif include_media and kind == "photo":
                    _embedded_media(raw, attachment, ordinal)
        elif _has(child, "app"):
            link = child.find("a")
            raw["HTML parts"].append(
                {
                    "part": ordinal,
                    "kind": "app",
                    "href": link.get("href", "") if link is not None else "",
                }
            )


def _row(root, headers, *, include_media):
    raw = dict.fromkeys(headers, "") | {
        "Chat Session": "",
        "Message ID": "",
        "Message Date": "",
        "Type": "Unknown",
        "Sender ID": "",
        "Sender Name": "",
        "Service": "",
        "Attachment": "",
        "Attachment type": "",
        "Replying to": "",
        "Reactions": "",
        "Text": "",
        "HTML timestamp": "",
        "HTML parts": [],
        "HTML attachments": [],
        "HTML reason": "",
    }
    containers = [
        n for n in root if n.tag == "div" and (_has(n, "sent") or _has(n, "received"))
    ]
    if len(containers) != 1:
        raw["HTML reason"] = AMBIGUOUS
        return raw
    container = containers[0]
    header_unambiguous = _header(container, raw)
    if header_unambiguous and _has(container, "sent") != _has(container, "received"):
        raw["Type"] = "Outgoing" if _has(container, "sent") else "Incoming"
    services = set(container.get("class", "").split()) & {
        "iMessage",
        "SMS",
        "MMS",
        "RCS",
    }
    if len(services) == 1:
        raw["Service"] = services.pop()
    elif services:
        raw["Type"] = "Unknown"
    bubbles, reactions, replies = [], [], []
    ordinal = 0
    for node in container:
        if _has(node, "message_part"):
            ordinal += 1
            if ordinal > MAX_PARTS:
                raise AnalysisError("imessage_import_limit")
            _read_part(raw, node, ordinal, bubbles, include_media=include_media)
        elif _has(node, "tapbacks"):
            reactions.extend(
                _text(child).strip() for child in node if _has(child, "tapback")
            )
        elif _has(node, "replies"):
            replies.extend(
                child.get("id")
                for child in node
                if _has(child, "reply") and canonical_message_uuid(child.get("id", ""))
            )
        elif _has(node, "shared_location"):
            raw["HTML location event"] = _text(node).strip()
    raw["Text"] = "\n".join(bubbles)
    raw["Reactions"] = "\n".join(reactions)
    if replies:
        raw["HTML reply IDs"] = replies
    if "HTML location event" in raw and not raw["Text"]:
        raw["Type"], raw["HTML reason"] = "Notification", LOCATION
    elif (
        raw["Type"] == "Unknown"
        or not raw["Sender Name"]
        or (raw["Type"] == "Incoming" and raw["Sender Name"] == "Me")
    ):
        raw["Type"], raw["HTML reason"] = "Unknown", AMBIGUOUS
    elif not raw["Text"] and not any(
        asset["path"] for asset in raw["HTML attachments"]
    ):
        raw["HTML reason"] = MISSING_IMAGE if raw["HTML attachments"] else UNSUPPORTED
    return raw


class _Reader(HTMLParser):
    """Build at most one bounded message subtree, tracking decoded character spans."""

    def __init__(self, headers, *, include_media):
        super().__init__(convert_charrefs=True)
        self.headers = headers
        self.include_media = include_media
        self.tree = None
        self.tags = []
        self.source_offset = self.start = self.nodes = self.count = 0
        self.pending = None
        self.rows = deque()
        self.recognized = False

    def updatepos(self, i, j):
        # HTMLParser advances this cursor after each complete token, including
        # the actual closing tag, across feed() boundaries.
        self.source_offset += j - i
        if (
            self.tree is not None
            and self.source_offset - self.start > MAX_MESSAGE_CHARS
        ):
            raise AnalysisError("imessage_import_limit")
        if self.pending is not None:
            self.count += 1
            self.rows.append((self.count, self.start, self.source_offset, self.pending))
            self.pending = None
        return super().updatepos(i, j)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.tree is None:
            if tag != "div" or "message" not in (attrs.get("class") or "").split():
                return
            self.tree = TreeBuilder()
            self.start = self.source_offset
            self.nodes = 0
        self.nodes += 1
        if self.nodes > MAX_TAGS or len(self.tags) >= MAX_DEPTH:
            raise AnalysisError("imessage_import_limit")
        self.tree.start(
            tag,
            {
                k: v or ""
                for k, v in attrs.items()
                if k in {"class", "href", "src", "id"}
            },
        )
        # Some exports embed the closing audio tag in an unclosed start tag.
        # Treat that exact exporter spelling as a complete empty player.
        if tag in VOID or (
            self.include_media
            and tag == "audio"
            and self.get_starttag_text().lower().endswith(" </audio>")
        ):
            self.tree.end(tag)
        else:
            self.tags.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self.tree is not None:
            self.tree.data(data)

    def handle_endtag(self, tag):
        if self.tree is None or tag in VOID:
            return
        if not self.tags or self.tags[-1] != tag:
            raise AnalysisError("imessage_invalid_format")
        self.tree.end(tag)
        self.tags.pop()
        if not self.tags:
            root = self.tree.close()
            self.tree = None
            self.pending = _row(root, self.headers, include_media=self.include_media)
            self.recognized |= bool(
                self.pending["HTML timestamp"] and self.pending["Sender Name"]
            )


def html_rows(binary_stream, *, byte_limit, headers=(), include_media=True):
    """Yield (ordinal, start, end, fields) from UTF-8 bytes. Offsets exclude a BOM."""
    reader = _Reader(headers, include_media=include_media)
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    size = 0
    try:
        while chunk := binary_stream.read(min(CHUNK_BYTES, byte_limit - size + 1)):
            size += len(chunk)
            if size > byte_limit:
                raise AnalysisError("imessage_import_limit")
            if b"\x00" in chunk:
                raise AnalysisError("imessage_invalid_format")
            reader.feed(decoder.decode(chunk))
            if len(reader.rawdata) > MAX_MESSAGE_CHARS:
                raise AnalysisError("imessage_import_limit")
            while reader.rows:
                yield reader.rows.popleft()
        reader.feed(decoder.decode(b"", final=True))
        reader.close()
    except (UnicodeError, AssertionError) as exc:
        raise AnalysisError("imessage_invalid_format") from exc
    if reader.tree is not None or not reader.recognized:
        raise AnalysisError("imessage_invalid_format")
    yield from reader.rows
