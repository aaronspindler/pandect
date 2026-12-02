"""Synthetic structure, provenance, and resource boundaries for HTML conversations."""

from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from core.analysis.errors import AnalysisError
from phone.analysis.deterministic import message_html

FIRST_ID = UUID(int=1)


def message_html_fixture(
    parts,
    *,
    native_id=FIRST_ID,
    direction="sent iMessage",
    sender="Me",
    timestamp="Jan 02, 2025  1:02:03 PM",
    extra="",
):
    return (
        f'<div class="message"><div class="{direction}"><p>'
        f'<span class="timestamp"><a href="sms://open?message-guid={native_id}">'
        f"{timestamp}</a> (Read after 1 second)</span>"
        f'<span class="sender">{sender}</span></p>{parts}{extra}</div></div>'
    )


def part(content):
    return f'<div class="message_part">{content}</div>'


def read(source, **kwargs):
    data = source.encode("utf-8") if isinstance(source, str) else source
    return list(
        message_html.html_rows(
            BytesIO(data), byte_limit=kwargs.pop("byte_limit", len(data)), **kwargs
        )
    )


class MessageHTMLParserTests(TestCase):
    def test_decoded_offsets_across_chunks_and_nested_reply_context(self):
        reply_id = UUID(int=2)
        reply = message_html_fixture(
            part('<span class="bubble">second</span>'),
            native_id=reply_id,
            direction="received",
            sender="Someone",
            extra=f'<span class="reply_anchor"><a href="#{reply_id}">here</a></span>',
        )
        first = message_html_fixture(
            part(
                '<span class="bubble">  Wrîté &amp; <u>read</u><br>\n again.  </span>'
            ),
            extra=(
                '<div class="tapbacks"><div class="tapback">'
                '<span class="tapback"><b>Loved</b>'
                " by Someone</span></div></div>"
                f'<div class="replies"><div class="reply" id="{reply_id}">'
                f"{reply}</div></div>"
            ),
        )
        html = f"<html>\r\n<body>✨{first}\r\n{reply}</body></html>"
        with patch.object(message_html, "CHUNK_BYTES", 19):
            a, b = read(html.encode("utf-8-sig"), headers=("Subject",))
        self.assertEqual(a[:3], (1, html.index(first), html.index(first) + len(first)))
        self.assertEqual(
            b[:3], (2, html.rindex(reply), html.rindex(reply) + len(reply))
        )
        self.assertEqual(a[3]["Text"], "  Wrîté & read\n\n again.  ")
        self.assertEqual(a[3]["Reactions"], "Loved by Someone")
        self.assertEqual(a[3]["HTML reply IDs"], [str(reply_id)])
        self.assertEqual(a[3]["Subject"], "")
        self.assertEqual(a[3]["Message Date"], "2025-01-02 13:02:03")
        self.assertEqual(a[3]["HTML timestamp"], "Jan 02, 2025  1:02:03 PM")
        self.assertEqual(a[3]["HTML receipt"], "(Read after 1 second)")
        self.assertEqual(a[3]["Service"], "iMessage")
        self.assertEqual((b[3]["Service"], b[3]["Type"]), ("", "Incoming"))
        self.assertEqual(b[3]["Message ID"], str(reply_id))
        self.assertEqual(b[3]["HTML reply anchor"], f"#{reply_id}")
        self.assertEqual(b[3]["Replying to"], "")
        self.assertEqual(b[3]["Text"], "second")

    def test_ordered_images_and_unavailable_parts_without_preview_artwork(self):
        body = "".join(
            (
                part(
                    '<div class="attachment"><img src="attachments/a/one%20photo.jpg"'
                    ' loading="lazy"></div>'
                ),
                part(
                    '<span class="bubble">caption<img class="inline_sticker"'
                    ' src="./attachments/shared/icon.PNG"></span>'
                ),
                part(
                    '<span class="attachment_error">Unable to locate attachment:'
                    " missing.heic</span>"
                ),
                part(
                    '<span class="attachment_error">Attachment does not exist!</span>'
                ),
                part(
                    '<div class="app"><a href="https://example.test/link">'
                    '<div class="app_header">'
                    '<img src="https://example.test/cover.jpg"></div></a></div>'
                ),
            )
        )
        row = read(message_html_fixture(body))[0][3]
        self.assertEqual(row["Text"], "caption")
        self.assertEqual(row["HTML reason"], "")
        self.assertEqual(
            row["HTML attachments"],
            [
                {
                    "part": 1,
                    "source_part": 1,
                    "kind": "photo",
                    "path": "a/one photo.jpg",
                    "name": "one photo.jpg",
                },
                {
                    "part": 2,
                    "source_part": 2,
                    "kind": "sticker",
                    "path": "shared/icon.PNG",
                    "name": "icon.PNG",
                },
                {
                    "part": 3,
                    "source_part": 3,
                    "kind": "unavailable",
                    "path": "",
                    "name": "missing.heic",
                },
                {
                    "part": 4,
                    "source_part": 4,
                    "kind": "unavailable",
                    "path": "",
                    "name": "",
                },
            ],
        )
        self.assertEqual(
            row["HTML parts"][-1],
            {"part": 5, "kind": "app", "href": "https://example.test/link"},
        )

    def test_photo_only_and_multipart_content_retain_distinct_occurrences(self):
        photo = part(
            '<div class="attachment"><img src="attachments/chat/photo.png">'
            '<img src="attachments/chat/photo.png"></div>'
        )
        row = read(message_html_fixture(photo))[0][3]
        self.assertEqual((row["Text"], row["HTML reason"]), ("", ""))
        self.assertEqual([r["part"] for r in row["HTML attachments"]], [1, 2])
        self.assertEqual([r["source_part"] for r in row["HTML attachments"]], [1, 1])
        parts = part('<span class="bubble">one</span>') + part(
            '<span class="bubble">two</span>'
        )
        self.assertEqual(read(message_html_fixture(parts))[0][3]["Text"], "one\ntwo")

    def test_exported_recordings_and_video_fallback_paths(self):
        parts = part(
            '<div class="attachment"><div><audio controls'
            ' src="attachments/chat/Voice%20Message.caf" type="x-caf; codecs=opus"'
            " </audio></div><hr>"
            '<span class="transcription">Exporter transcript</span></div>'
        ) + part(
            '<div class="attachment"><video controls>'
            '<source src="attachments/chat/clip.mov" type="video/quicktime">'
            '<source src="attachments/chat/clip.mov"></video></div>'
        )
        row = read(message_html_fixture(parts))[0][3]
        self.assertEqual((row["Text"], row["HTML reason"]), ("", ""))
        self.assertEqual(
            [(a["kind"], a["path"]) for a in row["HTML attachments"]],
            [("audio", "chat/Voice Message.caf"), ("video", "chat/clip.mov")],
        )

    def test_media_is_scoped_to_export_attachments_and_preserves_legacy_parsing(self):
        body = part(
            '<div class="attachment"><audio src="attachments/chat/voice.m4a"></audio>'
            '<video src="../attachments/chat/clip.mov"></video></div>'
        ) + part(
            '<div class="app"><audio src="attachments/chat/track.m4a"></audio></div>'
        )
        source = message_html_fixture(body)
        row = read(source)[0][3]
        self.assertEqual(
            [(a["kind"], a["path"]) for a in row["HTML attachments"]],
            [("audio", "chat/voice.m4a"), ("video", "")],
        )
        legacy = read(source, include_media=False)[0][3]
        self.assertEqual(legacy["HTML attachments"], [])
        self.assertEqual(legacy["HTML reason"], message_html.UNSUPPORTED)

    def test_conflicting_sender_location_and_unsupported_markup(self):
        loc = read(
            message_html_fixture(
                '<span class="shared_location">Stopped sharing location</span>',
                direction="received",
            )
        )[0][3]
        self.assertEqual(
            (loc["Type"], loc["HTML reason"]), ("Notification", message_html.LOCATION)
        )
        ambiguous = read(
            message_html_fixture(
                part('<span class="bubble">hello</span>'), direction="received"
            )
        )[0][3]
        self.assertEqual(
            (ambiguous["Type"], ambiguous["HTML reason"]),
            ("Unknown", message_html.AMBIGUOUS),
        )
        card = read(
            message_html_fixture(
                part('<div class="app"><a href="example">a link</a></div>')
            )
        )[0][3]
        self.assertEqual(
            (card["Text"], card["HTML reason"]), ("", message_html.UNSUPPORTED)
        )
        bad_date = read(message_html_fixture("", timestamp="Feb 31, 2025 12:00:00 PM"))[
            0
        ][3]
        self.assertEqual(bad_date["Message Date"], bad_date["HTML timestamp"])

    def test_only_safe_image_paths_from_the_selected_folder(self):
        urls = (
            "../attachments/foo.jpg",
            "attachments/%2e%2e/foo.jpg",
            "attachments/a%2fb.jpg",
            "attachments/a%5cb.jpg",
            "attachments/a%252fb.jpg",
            "attachments//foo.jpg",
            "attachments/dir/./foo.jpg",
            "attachments/dir/../foo.jpg",
            "other/foo.jpg",
            "/attachments/foo.jpg",
            "file:///attachments/foo.jpg",
            "https://example.test/foo.png",
            "//example.test/attachments/foo.png",
            "data:image/png;base64,value",
            "attachments/file.jpg?x=1",
            "attachments/file.jpg#part",
            "attachments/test.svg",
            "attachments/test%00.png",
            "attachments/" + "x" * 1021 + ".png",
        )
        for url in urls:
            with self.subTest(url=url[:45]):
                row = read(
                    message_html_fixture(
                        part(f'<div class="attachment"><img src="{url}"></div>')
                    )
                )[0][3]
                self.assertEqual(row["HTML reason"], message_html.MISSING_IMAGE)
                self.assertEqual(row["HTML attachments"][0]["path"], "")

    def test_malformed_inputs_fail_and_limits_apply_while_streaming(self):
        row = message_html_fixture(part('<span class="bubble">hello</span>'))
        for bad in ("<div>No messages</div>", row[:-6], row + "\x00", b"\xff"):
            with (
                self.subTest(bad=str(bad)[:18]),
                self.assertRaisesRegex(AnalysisError, "^imessage_invalid_format$"),
            ):
                read(bad)
        with self.assertRaisesRegex(AnalysisError, "^imessage_import_limit$"):
            read(row, byte_limit=len(row) - 1)
        with (
            patch.object(message_html, "MAX_DEPTH", 3),
            self.assertRaisesRegex(AnalysisError, "^imessage_import_limit$"),
        ):
            read(row)
        with (
            patch.object(message_html, "MAX_MESSAGE_CHARS", 128),
            self.assertRaisesRegex(AnalysisError, "^imessage_import_limit$"),
        ):
            read(row)
        with (
            patch.object(message_html, "MAX_PARTS", 1),
            self.assertRaisesRegex(AnalysisError, "^imessage_import_limit$"),
        ):
            read(message_html_fixture(part("") + part("")))
