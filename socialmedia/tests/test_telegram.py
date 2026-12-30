"""Single, partial public channel exports. No Telegram client or requests."""

from datetime import UTC, datetime
from unittest import TestCase

from core.message_json import message_source_row
from socialmedia.telegram import (
    MAX_BYTES,
    MAX_ENTRIES,
    ChannelError,
    compare_channels,
    public_address,
    read_channel,
)
from socialmedia.tests.telegram_fixtures import CHANNEL, ORIGIN, changed, export, notice


class ChannelTests(TestCase):
    def test_display_data_is_distinct_from_ids_and_exact_source(self):
        raw = export(notice(15, "Harbour café"), changed())
        channel = read_channel(raw)
        self.assertEqual(channel.id, CHANNEL)
        self.assertEqual(channel.name, "Ferry notices")
        self.assertEqual(channel.first, datetime(2025, 1, 2, 16, tzinfo=UTC))
        self.assertEqual(channel.last, channel.first)
        item = channel.entries[1]
        self.assertEqual(item.text, "Now Pier 4 at noon.")
        self.assertEqual(item.edited, datetime(2025, 1, 2, 16, 5, tzinfo=UTC))
        self.assertEqual(item.row, 2)
        self.assertEqual(item.data, changed())
        self.assertEqual(
            item.media, [("Photo", "photos/pier.jpg"), ("File", "(File not included.)")]
        )
        original = message_source_row(raw, 1, max_bytes=MAX_BYTES)
        self.assertIn(r"caf\u00e9", original)
        self.assertIn('\n      "id": 15,', original)
        self.assertIn(original.encode(), raw)
        self.assertNotIn("Pier 4", original)

    def test_titles_unknown_dates_unavailable_context_and_duplicate_rows(self):
        channel = read_channel(
            export(
                notice(
                    2,
                    "",
                    type="service",
                    action="edit_group_title",
                    title="Dock notices",
                    actor="Duty",
                    actor_id="user8",
                ),
                notice(4, "", photo="(File not included.)"),
                notice(5, date_unixtime=None),
                notice(5, "Correction"),
                notice(
                    12,
                    file="../../report.txt",
                    thumbnail="https://example.invalid/pixel",
                ),
            )
        )
        self.assertEqual(channel.entries[0].data["title"], "Dock notices")
        self.assertFalse(channel.entries[0].reviewable)
        self.assertTrue(channel.entries[1].reviewable)
        self.assertIsNone(channel.entries[2].published)
        self.assertEqual(channel.unknown, 1)
        self.assertEqual([e.row for e in channel.entries if e.repeated], [3, 4])
        self.assertEqual(
            [p for _, p in channel.entries[-1].media],
            ["../../report.txt", "https://example.invalid/pixel"],
        )

    def test_compare_same_channel_reports_observations_and_refuses_ambiguous_pairs(
        self,
    ):
        first = read_channel(
            export(notice(), notice(11), notice(12), notice(13), notice(13))
        )
        other = read_channel(
            export(changed(), notice(12), notice(13), notice(25), name="Ferry updates")
        )
        compare_channels(first, other)
        self.assertEqual(
            [entry.comparison for entry in first.entries],
            ["Different", "Only in this file", "Same", "Repeated ID", "Repeated ID"],
        )
        self.assertEqual(first.entries[0].other_row, 1)
        self.assertEqual(first.entries[2].other_row, 2)
        self.assertIsNone(first.entries[3].other_row)
        with self.assertRaises(ChannelError):
            compare_channels(first, read_channel(export(notice(), id=CHANNEL + 1)))

    def test_equal_looking_json_values_and_empty_media(self):
        first = read_channel(export(notice(views=True), notice(22, "", photo="")))
        second = read_channel(export(notice(views=1)))
        compare_channels(first, second)
        self.assertEqual(first.entries[0].comparison, "Different")
        self.assertFalse(first.entries[1].reviewable)
        compare_channels(first, read_channel(export()))
        self.assertIsNone(first.entries[0].other_row)

    def test_differences_below_float_precision_remain_visible(self):
        raw = export(notice(location_information={"latitude": "PLACE"}))
        for left, right in (
            (b"45.123456789012345", b"45.123456789012346"),
            (b"1e400", b"2e400"),
            (b"1.0", b'"1.0"'),
        ):
            a = read_channel(raw.replace(b'"PLACE"', left))
            b = read_channel(raw.replace(b'"PLACE"', right))
            self.assertEqual(compare_channels(a, b)["different"], 1)

    def test_empty_partial_and_bounds(self):
        empty = read_channel(export())
        self.assertEqual(empty.entries, [])
        self.assertIsNone(empty.first)
        self.assertIsNone(empty.last)
        self.assertEqual(
            len(
                read_channel(
                    export(*[notice(i + 1) for i in range(MAX_ENTRIES)])
                ).entries
            ),
            MAX_ENTRIES,
        )
        for raw in (
            export(*[notice(i + 1) for i in range(MAX_ENTRIES + 1)]),
            export() + b" " * MAX_BYTES,
            export().replace(b"[]", b"[" * 60 + b"]" * 60),
            b'{"name":"test","type":"public_channel","id":1,"messages":[],"messages":[]}',
            export(notice(text="\ud800")),
            export(notice(text="bad\0text")),
            export(notice(text=[{"type": "bold", "text": True}])),
            export(notice(reply_to_message_id=[])),
            export(notice(text=44)),
            export(notice(0)),
            export(notice(True)),
            export(notice(2**52)),
            export(notice(date_unixtime="not a time")),
            export(notice(type="removed")),
            export(notice(**{"from": []})),
            export(notice(author=float("nan"))),
            b"\xff",
            b"[]",
            export(None),
        ):
            with self.subTest(size=len(raw)), self.assertRaises(ChannelError):
                read_channel(raw)

    def test_no_private_group_account_archive_or_mixed_input(self):
        for raw in (
            export(notice(), type="private_channel"),
            export(notice(), type="public_supergroup"),
            export(notice(), type="personal_chat"),
            export(notice(), id=True),
            export(notice(), id=2**52),
            export(notice(), chats={"list": []}),
            export(notice(), personal_information={}),
            export(notice(self_destruct_period_seconds=3)),
            b'{"chats":{"list":[]}}',
        ):
            with self.assertRaises(ChannelError):
                read_channel(raw)
        for url in (ORIGIN, ORIGIN + "/42", ORIGIN.replace("t.me/", "t.me/s/")):
            self.assertTrue(public_address(url), url)
        for url in (
            "https://t.me/+abcde",
            "https://t.me/c/123/45",
            "https://t.me/joinchat/Invite",
            "https://example.org",
            "https://t.me.evil.invalid/ferry",
            "http://t.me/Ferry",
            ORIGIN + "?start=1",
            ORIGIN + "/0",
            ORIGIN + "/23/456",
        ):
            self.assertFalse(public_address(url), url)
