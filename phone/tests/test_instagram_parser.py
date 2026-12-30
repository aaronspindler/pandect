import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest import TestCase

from core.message_json import MAX_JSON_DEPTH
from phone.instagram_parser import (
    MAX_PAGE_BYTES,
    MAX_THREAD_BYTES,
    InstagramImportError,
    instagram_page_gaps,
    instagram_page_path,
    instagram_source_row,
    parse_instagram_page,
    repair_instagram_text,
    validate_instagram_pages,
)

THREAD = "your_instagram_activity/messages/inbox/fictional_thread"


def raw_page(messages, **extra):
    return json.dumps(
        {
            "participants": [{"name": "Example A"}, {"name": "Example B"}],
            "title": "Sample conversation",
            "thread_path": THREAD,
            "messages": messages,
            **extra,
        }
    ).encode()


def message(**fields):
    return {
        "sender_name": "Example A",
        "timestamp_ms": 1_000_000_000_125,
        **fields,
    }


class InstagramJSONParserTests(TestCase):
    def test_export_root_and_selected_conversation_use_same_paths(self):
        raw = raw_page(
            [
                message(photos=[{"uri": f"{THREAD}/photos/named"}]),
                message(videos=[{"uri": f"{THREAD}/videos/clip.mp4"}]),
            ]
        )
        paths = (
            ("message_1.json", ""),
            ("fictional_thread/message_1.json", "fictional_thread/"),
            (f"{THREAD}/message_1.json", f"{THREAD}/"),
        )
        for page_path, prefix in paths:
            with self.subTest(page_path=page_path):
                page = parse_instagram_page(raw, page_path)
                photo, video = page.messages
                self.assertEqual(photo.attachments[0].path, f"{prefix}photos/named")
                self.assertEqual(photo.attachments[0].kind, "image")
                self.assertEqual(photo.attachments[0].pointer, "/messages/0/photos/0")
                self.assertEqual(photo.pointer, "/messages/0")
                self.assertEqual(photo.text, "")
                self.assertEqual(photo.issue, "")
                self.assertEqual(video.attachments[0].path, f"{prefix}videos/clip.mp4")
                self.assertEqual(video.attachments[0].kind, "video")
                self.assertEqual(video.issue, "")

    def test_attachment_uses_exact_namespace_and_original_occurrence(self):
        raw = raw_page(
            [
                message(
                    content="A caption",
                    photos=[
                        {"uri": "photos/first/same.jpg"},
                        {"uri": "inbox/fictional_thread/photos/second/same.jpg"},
                        {"uri": "inbox/other_thread/photos/first/same.jpg"},
                        {"uri": "https://invalid.example/photo.jpg"},
                        {"uri": "photos/../other.jpg"},
                        {"uri": "photos/%2e%2e/other.jpg"},
                    ],
                    sticker={"uri": "stickers/sticker.gif"},
                )
            ]
        )
        row = parse_instagram_page(raw, "message_1.json").messages[0]
        self.assertEqual(
            [part.path for part in row.attachments],
            ["photos/first/same.jpg", "photos/second/same.jpg", "", "", "", "", ""],
        )
        self.assertEqual([part.part for part in row.attachments], list(range(1, 8)))
        self.assertEqual(row.attachments[6].kind, "unsupported")
        self.assertEqual(row.attachments[6].pointer, "/messages/0/sticker")
        self.assertTrue(all(part.issue for part in row.attachments[2:]))

    def test_page_rejects_unrelated_folder_or_unsafe_relative_path(self):
        raw = raw_page([message(content="Example")])
        for bad in (
            "../message_1.json",
            "/message_1.json",
            "root\\message_1.json",
            "message_01.json",
            "message_0.json",
            "case/other/message_1.json",
            "your_instagram_activity/messages/inbox/other/message_1.json",
        ):
            with self.subTest(bad=bad), self.assertRaises(InstagramImportError):
                parse_instagram_page(raw, bad)
        self.assertEqual(instagram_page_path("message_2.json"), "message_2.json")

    def test_page_order_and_gaps_respect_number_not_picker_order(self):
        raw = raw_page([message(content="Example")])
        pages = validate_instagram_pages(
            [
                parse_instagram_page(raw, f"message_{number}.json")
                for number in (10, 2, 5)
            ]
        )
        self.assertEqual([page.number for page in pages], [2, 5, 10])
        self.assertEqual(
            instagram_page_gaps(page.number for page in pages),
            ((1, 1), (3, 4), (6, 9)),
        )
        with self.assertRaisesRegex(InstagramImportError, "duplicate"):
            validate_instagram_pages([pages[0], pages[0]])
        with self.assertRaisesRegex(InstagramImportError, "JSON size"):
            validate_instagram_pages(
                [replace(pages[0], size_bytes=MAX_THREAD_BYTES + 1)]
            )
        with self.assertRaisesRegex(InstagramImportError, "one Instagram conversation"):
            validate_instagram_pages(
                [pages[0], replace(pages[1], thread_path="inbox/different_thread")]
            )

    def test_oversized_attachment_filename_keeps_the_caption(self):
        raw = raw_page(
            [message(content="Caption", photos=[{"uri": f"photos/{'a' * 256}"}])]
        )
        row = parse_instagram_page(raw, "message_1.json").messages[0]
        self.assertEqual(row.text, "Caption")
        self.assertEqual(row.attachments[0].path, "")
        self.assertIn("filename is too long", row.attachments[0].issue)

    def test_duplicate_display_name_leaves_attribution_uncertain(self):
        raw = raw_page(
            [message(content="Example"), message(sender_name="", content="Another")],
            participants=[
                {"name": "Example A"},
                {"name": "Example A"},
                {"name": "Silent"},
            ],
        )
        page = parse_instagram_page(raw, "message_1.json")
        self.assertEqual(page.participants, ("Example A", "Example A", "Silent"))
        self.assertIn("More than one", page.messages[0].issue)
        self.assertIn("usable sender", page.messages[1].issue)

    def test_timestamp_and_encoding_keep_original_source_accessible(self):
        # Simulate the exporter writing UTF-8 bytes as escaped Latin-1 text.
        broken = "é 😀".encode().decode("latin-1")
        raw = raw_page([message(content=f"東京 {broken} déjà")])
        row = parse_instagram_page(raw, "message_1.json").messages[0]
        self.assertEqual(row.occurred_at, datetime(2001, 9, 9, 1, 46, 40, 125000, UTC))
        self.assertEqual(row.timestamp_ms, 1_000_000_000_125)
        self.assertEqual(row.text, "東京 é 😀 déjà")
        self.assertTrue(row.text_repaired)
        self.assertEqual(
            json.loads(instagram_source_row(raw, 1))["content"], f"東京 {broken} déjà"
        )
        self.assertEqual(
            repair_instagram_text("Already readable: Café 😀"),
            "Already readable: Café 😀",
        )

    def test_retained_source_view_preserves_escapes_and_whitespace(self):
        first = (
            r'{"content": "look at \"[x]\" \\ and \u00e9", '
            r'"share": { "link": "http://example.invalid"}}'
        )
        second = '{ "content": "same text" }'
        prefix = '\ufeff{"unused": [1, {"x":2}], "messages": [\n '
        raw = (prefix + f"{first} , {second}, {second}]}}").encode()
        self.assertEqual(instagram_source_row(raw, 1), first)
        self.assertEqual(instagram_source_row(raw, 2), second)
        self.assertEqual(instagram_source_row(raw, 3), second)
        for number in (0, 4, True):
            with self.subTest(number=number), self.assertRaises(InstagramImportError):
                instagram_source_row(raw, number)

    def test_malformed_rows_remain_countable_without_synthetic_source(self):
        raw = raw_page(
            [
                False,
                message(content="Text without time", timestamp_ms=True),
                message(content="Unreadable \ud800"),
                message(share={"link": "https://example.invalid"}),
            ]
        )
        rows = parse_instagram_page(raw, "message_1.json").messages
        self.assertEqual([row.source_row for row in rows], [1, 2, 3, 4])
        self.assertIn("not a message object", rows[0].issue)
        self.assertIsNone(rows[1].occurred_at)
        self.assertTrue(rows[1].time_issue)
        self.assertEqual(rows[1].issue, "")
        self.assertIn("message text is invalid", rows[2].issue)
        self.assertIn("no message text or supported", rows[3].issue)

    def test_structural_limits_and_ambiguous_keys_fail_closed(self):
        for raw in (
            b" " * (MAX_PAGE_BYTES + 1),
            b"[" * (MAX_JSON_DEPTH + 1) + b"]" * (MAX_JSON_DEPTH + 1),
            b'{"messages": [], "messages": []}',
            b'{"messages": [NaN]}',
            b"\xff",
        ):
            with self.assertRaises(InstagramImportError):
                parse_instagram_page(raw, "message_1.json")
