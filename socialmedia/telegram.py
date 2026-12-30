"""Read one supplied Telegram Desktop public channel. Never resolve names or paths."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from core.message_json import MessagePageError, read_page

MAX_BYTES = 512 * 1024
MAX_ENTRIES = 500
MEDIA = (
    ("photo", "Photo"),
    ("file", "File"),
    ("thumbnail", "Thumbnail"),
    ("contact_vcard", "Contact card"),
)
LABELS = (
    "from",
    "from_id",
    "author",
    "forwarded_from",
    "forwarded_from_id",
    "saved_from",
    "via_bot",
    "reply_to_peer_id",
    "date",
    "edited",
    "media_type",
    "actor",
    "actor_id",
    "action",
    "title",
)


class ChannelError(ValueError):
    """An unsupported export or a comparison that cannot be made."""


PUBLIC_URL = (
    r"^https://t\.me/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:/[1-9][0-9]{0,15})?/?$"
)


def public_address(url):
    # A candidate URL, never proof of publication or account identity.
    return bool(re.fullmatch(PUBLIC_URL, url))


@dataclass
class Entry:
    row: int
    data: dict
    published: datetime | None
    edited: datetime | None
    text: str
    media: list
    repeated: bool = False
    comparison: str = ""
    other_row: int | None = None

    @property
    def reviewable(self):
        return self.data["type"] == "message" and bool(
            self.text.strip() or any(path.strip() for _, path in self.media)
        )


@dataclass
class Channel:
    id: int
    name: str
    entries: list[Entry]
    first: datetime | None
    last: datetime | None
    unknown: int


def _id(value):
    if type(value) is not int or not 0 < value < 2**52:
        raise ChannelError("A channel or message ID is invalid.")
    return value


def _time(seconds):
    if seconds is None:
        return None
    if not isinstance(seconds, str) or not re.fullmatch(r"[0-9]{1,10}", seconds):
        raise ChannelError("A message timestamp is invalid.")
    return datetime.fromtimestamp(int(seconds), UTC)


def _string(value):
    if not isinstance(value, str) or "\0" in value:
        raise ChannelError("A channel or message field has unsupported text.")
    try:
        value.encode()
    except UnicodeError:
        raise ChannelError("A text field has invalid Unicode.") from None
    return value


def _text(value):
    if not isinstance(value, list):
        return _string(value)
    return "".join(
        _string(part.get("text") if isinstance(part, dict) else part) for part in value
    )


def _entry(row, data):
    if not isinstance(data, dict) or data.get("type") not in ("message", "service"):
        raise ChannelError("An entry is not a Telegram message or service notice.")
    if "self_destruct_period_seconds" in data:
        raise ChannelError("Timed messages are outside this review.")
    _id(data.get("id"))
    if "reply_to_message_id" in data:
        _id(data["reply_to_message_id"])
    for field in LABELS:
        if field in data and data[field] is not None:
            _string(data[field])
    return Entry(
        row,
        data,
        _time(data.get("date_unixtime")),
        _time(data.get("edited_unixtime")),
        _text(data.get("text", "")),
        [(label, _string(data[key])) for key, label in MEDIA if key in data],
    )


def read_channel(raw):
    try:
        data = read_page(raw, max_bytes=MAX_BYTES, parse_float=Decimal)
    except InvalidOperation:
        raise ChannelError("A numeric field is outside the supported range.") from None
    except MessagePageError as error:
        raise ChannelError(str(error)) from None
    if (
        set(data) != {"name", "id", "type", "messages"}
        or data["type"] != "public_channel"
    ):
        raise ChannelError(
            "Choose one public channel, without private chats, groups or account data."
        )
    if len(data["messages"]) > MAX_ENTRIES:
        raise ChannelError("Choose a smaller export of up to 500 entries.")
    entries = [_entry(row, value) for row, value in enumerate(data["messages"], 1)]
    count = Counter(e.data["id"] for e in entries)
    for entry in entries:
        entry.repeated = count[entry.data["id"]] > 1
    times = [e.published for e in entries if e.published is not None]
    return Channel(
        _id(data["id"]),
        _string(data["name"]),
        entries,
        min(times, default=None),
        max(times, default=None),
        len(entries) - len(times),
    )


def _same(left, right):
    """Compare bounded JSON trees without rounding decimals or equating True with 1."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same(left[k], right[k]) for k in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def compare_channels(channel, other):
    """Only two unambiguous observations of the same ID can be paired."""
    if channel.id != other.id:
        raise ChannelError("Select another capture with the same channel ID.")
    candidates = {item.data["id"]: item for item in other.entries}
    for entry in channel.entries:
        entry.other_row = None
        match = candidates.get(entry.data["id"])
        if entry.repeated or (match and match.repeated):
            entry.comparison = "Repeated ID"
        elif not match:
            entry.comparison = "Only in this file"
        else:
            entry.other_row = match.row
            entry.comparison = "Same" if _same(entry.data, match.data) else "Different"
    counts = Counter(entry.comparison for entry in channel.entries)
    return {
        "same": counts["Same"],
        "different": counts["Different"],
        "absent": counts["Only in this file"],
        "repeated": counts["Repeated ID"],
    }
