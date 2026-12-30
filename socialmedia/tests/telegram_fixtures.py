"""Fictional observations in Telegram Desktop's single-chat format."""

import json

CHANNEL = 2**44 + 357
ORIGIN = "https://t.me/FictionalFerry"


def notice(post_id=21, text="Pier 2 at noon", **fields):
    return {
        "id": post_id,
        "type": "message",
        "date": "2025-01-02T11:00:00",
        "date_unixtime": "1735833600",
        "from": "Ferry office",
        "from_id": f"channel{CHANNEL}",
        "text": text,
        **fields,
    }


def export(*rows, **fields):
    data = {
        "name": "Ferry notices",
        "type": "public_channel",
        "id": CHANNEL,
        "messages": list(rows),
        **fields,
    }
    return json.dumps(data, indent=2, ensure_ascii=True).encode()


def changed():
    return notice(
        text=["Now ", {"type": "bold", "text": "Pier 4"}, " at noon."],
        reply_to_message_id=15,
        forwarded_from="Day shift",
        forwarded_from_id="channel62",
        saved_from="Waterfront",
        author="Duty clerk",
        edited="2025-01-02T11:05:00",
        edited_unixtime="1735833900",
        photo="photos/pier.jpg",
        file="(File not included.)",
    )
