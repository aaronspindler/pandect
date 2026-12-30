"""Read-only, line-addressable iCalendar originals."""

import hashlib
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase

from cases.models import CaseMembership
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence


def invitation(*fields, method="REQUEST", uid="handover@example.test", sequence=0):
    return "\r\n".join(
        (
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Pandect//Fixture//EN",
            f"METHOD:{method}",
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"SEQUENCE:{sequence}",
            "DTSTAMP:20260201T130000Z",
            "ORGANIZER:mailto:coordinator@example.test",
            *fields,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        )
    )


def calendar_file():
    zone = ";TZID=America/New_York:"
    return (
        invitation(
            "SUMMARY:Shift handover",
            f"DTSTART{zone}20260301T090000",
            f"DTEND{zone}20260301T100000",
            "RRULE:FREQ=WEEKLY;COUNT=4",
            "LOCATION:East\\, hall",
            "URL:https://example.test/invitation",
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            "DESCRIPTION:Reminder",
            "END:VALARM",
        )
        + invitation(
            f"RECURRENCE-ID{zone}20260308T090000",
            f"DTSTART{zone}20260309T110000",
            "SUMMARY:Changed handover",
            "LOCATION:West",
            "  hall",
            sequence=1,
        )
        + invitation(
            f"RECURRENCE-ID{zone}20260315T090000",
            "STATUS:CANCELLED",
            method="CANCEL",
            sequence=2,
        )
        + invitation(
            f"RECURRENCE-ID{zone}20260308T090000",
            'ATTENDEE;CN="Rae: A; B";PARTSTAT=ACCEPTED:mailto:rae@example.test',
            method="REPLY",
            sequence=1,
        )
    ).encode()


MARCH = ["2026-03-01", "2026-03-31"]


def preview(content, window=MARCH):
    return run_parser("document_preview", content, options={"calendar": window})[
        "calendar"
    ]


class CalendarPreviewTests(SimpleTestCase):
    def test_original_move_cancellation_and_reply_have_distinct_sources(self):
        content = calendar_file()
        result = preview(content)
        self.assertEqual(
            [e["kind"] for e in result["events"]],
            ["Invitation", "Moved", "Reply", "Cancelled"],
        )
        self.assertEqual(
            [s["kind"] for s in result["starts"]],
            ["Scheduled", "Moved", "Cancelled", "Scheduled"],
        )
        first, moved, cancelled, last = result["starts"]
        self.assertIn("UTC-05:00", first["when"])
        self.assertIn("2026-03-09 11:00", moved["when"])
        self.assertIn("UTC-04:00", moved["when"])
        self.assertIn("2026-03-08 09:00", moved["original"])
        self.assertIn("2026-03-15", cancelled["when"])
        self.assertIn("2026-03-22", last["when"])
        raw = content.decode().splitlines()
        self.assertTrue(raw[moved["line"] - 1].startswith("DTSTART"))
        self.assertTrue(raw[moved["original_line"] - 1].startswith("RECURRENCE-ID"))
        self.assertEqual(raw[cancelled["line"] - 1], "STATUS:CANCELLED")
        self.assertTrue(raw[cancelled["original_line"] - 1].startswith("RECURRENCE-ID"))
        for event in result["events"]:
            self.assertEqual(raw[event["line"] - 1], "BEGIN:VEVENT")
            for field in event["fields"]:
                self.assertTrue(raw[field["line"] - 1].startswith(field["name"]))
        self.assertIn("West hall", str(result["events"][1]["fields"]))
        self.assertIn("ACCEPTED", str(result["events"][2]["fields"]))
        self.assertEqual(preview(content), result)
        self.assertFalse(preview(content, [])["starts"])

    def test_date_window_includes_both_sides_of_a_move_only_once(self):
        for day in ("2026-03-08", "2026-03-09"):
            with self.subTest(day=day):
                selected = preview(calendar_file(), [day, day])["starts"]
                self.assertEqual([s["kind"] for s in selected], ["Moved"])
        self.assertFalse(
            preview(calendar_file(), ["2026-04-01", "2026-04-02"])["starts"]
        )

    def test_all_day_exclusions_additions_and_floating_time(self):
        file = invitation(
            "DTSTART;VALUE=DATE:20260301",
            "DTEND;VALUE=DATE:20260302",
            "RRULE:FREQ=DAILY;COUNT=3",
            "EXDATE;VALUE=DATE:20260302",
            "RDATE;VALUE=DATE:20260303,20260304,20260304",
        ) + invitation("DTSTART:20260305T130000", uid="separate")
        result = preview(file.encode())
        self.assertEqual(
            [s["kind"] for s in result["starts"]],
            ["Scheduled", "Excluded", "Scheduled", "Added", "Scheduled"],
        )
        self.assertIn("All day", result["starts"][0]["when"])
        self.assertIn("No time zone supplied", result["starts"][-1]["when"])
        self.assertIn("End (exclusive)", str(result["events"]))

    def test_clock_gap_is_skipped_without_counting_and_until_is_inclusive(self):
        daily = invitation(
            "DTSTART;TZID=America/New_York:20260307T023000",
            "RRULE:FREQ=DAILY;COUNT=2",
        )
        days = preview(daily.encode())["starts"]
        self.assertEqual([s["day"] for s in days], ["2026-03-07", "2026-03-09"])
        weekly = invitation(
            "DTSTART:20260302T140000Z",
            "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;UNTIL=20260316T140000Z",
        )
        self.assertEqual(
            [s["day"] for s in preview(weekly.encode())["starts"]],
            ["2026-03-02", "2026-03-04", "2026-03-16"],
        )

    def test_latest_sequence_ignores_duplicate_and_never_breaks_a_tie(self):
        old = invitation("DTSTART:20260301T100000Z")
        latest = invitation("DTSTART:20260302T100000Z", sequence=2)
        result = preview((latest + old + latest).encode())
        self.assertEqual(
            [e["verdict"] for e in result["events"]],
            ["Earlier version", "Latest supplied", "Duplicate"],
        )
        self.assertEqual([s["day"] for s in result["starts"]], ["2026-03-02"])
        self.assertEqual(len({e["line"] for e in result["events"]}), 3)
        clash = invitation("DTSTART:20260303T100000Z", sequence=2)
        other = invitation("DTSTART:20260304T100000Z", uid="independent")
        result = preview((old + latest + clash + other).encode())
        self.assertEqual([s["day"] for s in result["starts"]], ["2026-03-04"])
        self.assertIn("Conflicting updates", str(result["notes"]))
        self.assertEqual(
            sum(e["verdict"] == "Conflicting versions" for e in result["events"]), 2
        )
        cancelled = invitation(method="CANCEL", sequence=3)
        self.assertFalse(preview((latest + cancelled).encode())["starts"])

    def test_ambiguous_or_unsupported_rules_cannot_supply_starts(self):
        for fields in (
            ("RRULE:FREQ=MONTHLY",),
            ("RRULE:FREQ=DAILY;COUNT=0",),
            ("RRULE:FREQ=DAILY;UNTIL=20260301T090000Z;COUNT=2",),
            ("RRULE:FREQ=DAILY;BYSECOND=1,2,3",),
            ("RDATE;VALUE=PERIOD:20260301T090000Z/PT2H",),
            ("DTSTART:20260301T000000Z",),
            ("EXDATE:20260302T100000",),
            ("RECURRENCE-ID;RANGE=THISANDFUTURE:20260301T100000Z",),
            ("RECURRENCE-ID:20260302T100000Z",),
        ):
            with self.subTest(fields=fields):
                result = preview(
                    invitation("DTSTART:20260301T100000Z", *fields).encode()
                )
                self.assertFalse(result["starts"])
                self.assertIn("Starts withheld", str(result["notes"]))
                self.assertTrue(result["lines"])
        for value in (
            ";TZID=../remote:20260302T130000",
            ";TZID=Unknown/City:20260301T010101",
            ":20260230T140000Z",
            ";TZID=America/New_York:20260308T021500",
        ):
            with self.subTest(value=value):
                result = preview(invitation("DTSTART" + value).encode())
                self.assertFalse(result["starts"])
                self.assertTrue(result["notes"])

    def test_unmatched_cancellation_does_not_depend_on_the_date_window(self):
        from document.calendar_reader import inspect_calendar

        source = invitation("DTSTART:20260301T090000Z", "RRULE:FREQ=DAILY;COUNT=2")
        source += invitation(
            "RECURRENCE-ID:20260303T090000Z", method="CANCEL", sequence=1
        )
        for last in ("2026-03-02", "2026-03-03"):
            with self.subTest(last=last):
                result = inspect_calendar(source, [MARCH[0], last])
                self.assertFalse(result["starts"])
                self.assertIn("could not be matched", str(result["notes"]))

    def test_unreadable_reply_leaves_invitation_intact(self):
        from document.calendar_reader import inspect_calendar

        source = invitation("DTSTART:20260301T090000Z")
        source += invitation(
            "RECURRENCE-ID;TZID=Unknown/City:20260301T090000",
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:reader@example.test",
            method="REPLY",
        )
        source += invitation("DTSTART:bad", method="REPLY", sequence=-1)
        result = inspect_calendar(source, MARCH)
        self.assertEqual([s["day"] for s in result["starts"]], ["2026-03-01"])
        self.assertEqual(
            [e["kind"] for e in result["events"]], ["Invitation", "Reply", "Reply"]
        )
        self.assertIn("ACCEPTED", str(result["events"][1]["fields"]))
        self.assertIn("Reply", str(result["notes"]))
        self.assertNotIn("Starts withheld", str(result["notes"]))
        ambiguous = invitation("DTSTART:invalid", "METHOD:REPLY")
        self.assertIn("error", inspect_calendar(source + ambiguous, MARCH))

    def test_never_turn_malformed_claims_into_a_schedule(self):
        from document.calendar_reader import inspect_calendar

        start = "DTSTART:20260302T090000Z"
        for fields in (
            (start, "DTEND:20260302T080000Z"),
            (start, "DTEND:20260302T100000"),
            (start, "EXRULE:FREQ=DAILY"),
            (start, "STATUS:UNKNOWN"),
        ):
            with self.subTest(fields=fields):
                result = inspect_calendar(invitation(*fields), MARCH)
                self.assertFalse(result["starts"])
                self.assertTrue(result["notes"])
        ambiguous = invitation(start, "UID:another") + invitation(start, uid="another")
        self.assertIn("error", inspect_calendar(ambiguous, MARCH))
        invalid = invitation(start, sequence=-1) + invitation(start, sequence=2)
        result = inspect_calendar(invalid, MARCH)
        self.assertFalse(result["starts"])
        self.assertIsNone(result["events"][0]["sequence"])
        self.assertEqual(result["events"][1]["sequence"], 2)

    def test_date_changes_that_cross_the_interval_and_wrong_organizer(self):
        from document.calendar_reader import inspect_calendar

        regular = invitation("DTSTART:20260301T100000Z", "RRULE:FREQ=DAILY;COUNT=2")
        change = invitation(
            "RECURRENCE-ID:20260302T100000Z", "DTSTART:20260401T120000Z", sequence=1
        )
        moved = inspect_calendar(regular + change, ["2026-04-01"] * 2)
        self.assertEqual([s["kind"] for s in moved["starts"]], ["Moved"])
        bad = change.replace("coordinator@", "different@")
        result = inspect_calendar(regular + bad, MARCH)
        self.assertFalse(result["starts"])
        self.assertIn("Organizer", str(result["notes"]))
        self.assertNotIn("Latest supplied", str(result["events"]))

    def test_file_structure_and_work_limits_keep_literal_text(self):
        from document.calendar_reader import (
            MAX_CALENDAR_BYTES,
            MAX_EVENTS,
            MAX_LINE,
            MAX_LINES,
            inspect_calendar,
        )

        event = invitation("DTSTART:20260301T100000Z")
        for content in (
            event * (MAX_EVENTS + 1),
            "X" * (MAX_CALENDAR_BYTES + 1),
            "\n" * MAX_LINES,
            invitation("SUMMARY:" + "x" * MAX_LINE),
            event.replace("VERSION:2.0", "VERSION:1.0"),
            event.replace("END:VEVENT", "END:VALARM"),
            event.split("END:VEVENT")[0],
            invitation("ATTENDEE;CN=R;CN=S:test"),
            invitation("not a property"),
        ):
            self.assertIn("error", inspect_calendar(content, []))
        for content, dates in (
            (event, ["2026-01-01", "2026-05-01"]),
            (event, MARCH[::-1]),
            (
                invitation("DTSTART:19000301T100000Z", "RRULE:FREQ=DAILY;COUNT=999999"),
                MARCH,
            ),
            (
                "".join(
                    invitation(
                        "DTSTART:20260101T100000Z", "RRULE:FREQ=DAILY", uid=str(i)
                    )
                    for i in range(3)
                ),
                ["2026-01-01", "2026-04-03"],
            ),
        ):
            result = inspect_calendar(content, dates)
            self.assertLessEqual(len(result["starts"]), 256)
            self.assertIn("Starts withheld", str(result["notes"]))

    def test_only_the_original_reader_recognizes_calendar_data_and_never_follows_urls(
        self,
    ):
        from document.calendar_reader import inspect_calendar

        content = calendar_file()
        for operation in ("document_preview", "document"):
            parsed = run_parser(operation, content)
            self.assertEqual(parsed["text"], content.decode())
            self.assertNotIn("calendar", parsed)
        with patch("socket.socket.connect", side_effect=AssertionError):
            result = inspect_calendar(content.decode(), MARCH)
            self.assertEqual(len(result["starts"]), 4)
            self.assertIn("error", inspect_calendar("URL:https://example.test", MARCH))


class CalendarReaderTests(EvidenceViewTestMixin, TestCase):
    dates = {"calendar_from": MARCH[0], "calendar_to": MARCH[1]}

    def setUp(self):
        super().setUp()
        self.content = calendar_file().replace(
            b"Shift handover", b"<img src=https://example.test/x>"
        )
        self.source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Invitations",
            file=SimpleUploadedFile("invites.ICS", self.content),
        )
        self.detail = self.url("detail", self.source, kind="document")

    def test_roles_archived_reader_source_lines_and_original(self):
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            response = self.client.get(self.detail, {**self.dates, "type": "document"})
            self.assertContains(response, "Calendar invitations")
            self.assertContains(response, "Starts and exceptions")
            self.assertContains(response, "2026-03-09 11:00")
            self.assertContains(response, 'href="#calendar-line-11"')
            self.assertContains(response, 'id="calendar-line-11"')
            self.assertContains(
                response, "DTSTART;TZID=America/New_York:20260301T090000"
            )
            self.assertContains(response, 'href="#calendar-line-32">Source line 32')
            self.assertContains(
                response, 'href="#calendar-line-31">Original start on line 31'
            )
            self.assertContains(response, "ACCEPTED")
            self.assertContains(response, "&lt;img src=")
            self.assertNotContains(response, "<img src=https://example.test")
            self.assertNotContains(response, 'href="mailto:')
            self.assertNotContains(response, 'href="https://example.test')
            self.assertNotIn("calendar_from", response.context["list_url"])
            self.assertIn("calendar_from=2026-03-01", response.context["edit_suffix"])
        self.login("owner")
        self.client.post(self.url("archive", self.source, kind="document"))
        self.login("viewer")
        self.assertContains(
            self.client.get(self.detail, self.dates), "Starts and exceptions"
        )
        self.source.refresh_from_db()
        self.assertEqual(self.source.sha256, hashlib.sha256(self.content).hexdigest())
        download = self.client.get(self.url("download", self.source, kind="document"))
        self.assertEqual(b"".join(download.streaming_content), self.content)

    def test_invalid_dates_empty_busy_and_integrity_failure(self):
        from core.analysis.errors import AnalysisError

        self.login("owner")
        for dates in (
            {"calendar_to": MARCH[0]},
            {**self.dates, "calendar_from": "bad"},
            {**self.dates, "calendar_to": "2027-01-01"},
        ):
            response = self.client.get(self.detail, dates)
            self.assertContains(response, "Check the details below")
            self.assertNotContains(response, "Starts and exceptions")
            self.assertNotIn("calendar_from", response.context["edit_suffix"])
        self.assertContains(
            self.client.get(
                self.detail,
                {"calendar_from": "2027-01-01", "calendar_to": "2027-01-03"},
            ),
            "No starts to show",
        )
        with patch(
            "document.previews.run_parser", side_effect=AnalysisError("preview_busy")
        ):
            self.assertNotContains(self.client.get(self.detail), "Calendar invitations")
        DocumentEvidence.objects.filter(pk=self.source.pk).update(sha256="0" * 64)
        with patch("document.previews.run_parser") as parser:
            self.assertContains(
                self.client.get(self.detail), "check the retained original"
            )
            parser.assert_not_called()

    def test_outsider_revocation_and_foreign_case_reject_before_reading(self):
        self.login("viewer")
        self.assertContains(self.client.get(self.detail), "Calendar invitations")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        with patch("document.previews.read_source") as source:
            self.assertEqual(self.client.get(self.detail, self.dates).status_code, 404)
            self.login("outsider")
            self.assertEqual(self.client.get(self.detail, self.dates).status_code, 404)
            self.login("owner")
            other = self.detail.replace(str(self.case.pk), str(self.other_case.pk))
            self.assertNotEqual(other, self.detail)
            self.assertEqual(self.client.get(other, self.dates).status_code, 404)
            source.assert_not_called()
