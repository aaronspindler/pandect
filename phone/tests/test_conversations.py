"""Conversation reading, exact evidence links, and current case boundaries."""

from datetime import UTC, datetime, timedelta
from html import escape
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from django.core.files.base import ContentFile
from django.core.paginator import Paginator
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.analysis.result_reader import _add_import_rows
from core.analysis.services import start_run
from core.analysis.sources import Source
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.conversations import (
    MESSAGE_PREVIEW_LENGTH,
    conversation_url,
    message_match_position,
)
from phone.message_csv import IMESSAGE_PARSER_VERSION, WHATSAPP_PARSER_VERSION
from phone.models import CommunicationContext, TextMessageEvidence


class ConversationViewTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.correspondent = Person.objects.create(case=cls.case, first_name="Blair")
        cls.third_person = Person.objects.create(case=cls.case, first_name="Casey")
        cls.foreign_person = Person.objects.create(
            case=cls.other_case, first_name="Foreign person"
        )

    def message(self, **values):
        return TextMessageEvidence.objects.create(
            **(
                {
                    "case": self.case,
                    "uploaded_by": self.users["owner"],
                    "sender": self.person,
                    "recipient": self.correspondent,
                    "title": "Synthetic message",
                    "body": "Preserved original café\r\n  spacing.  ",
                }
                | values
            )
        )

    def document(self, **values):
        return DocumentEvidence.objects.create(
            **(
                {
                    "case": self.case,
                    "uploaded_by": self.users["owner"],
                    "title": "Retained export",
                    "file": ContentFile(b"Synthetic export", name="messages.csv"),
                }
                | values
            )
        )

    def context(self, message, document, row=1, **values):
        return CommunicationContext.objects.create(
            **(
                {
                    "case": message.case,
                    "message": message,
                    "source_document": document,
                    "source_sha256": document.sha256,
                    "source_row": row,
                    "source_start": row - 1,
                    "source_end": row,
                    "parser_version": "synthetic-v1",
                    "timezone": "America/Toronto",
                    "raw_sender": "Source account",
                    "native_message_id": f"source-message-{row}",
                    "source_context": {"raw_fields": {"Status": "Read"}},
                }
                | values
            )
        )

    def reader_url(self, first=None, second=None):
        first, second = sorted(
            [(first or self.person).pk, (second or self.correspondent).pk]
        )
        return reverse(
            "phone:conversation_detail",
            kwargs={
                "case_id": self.case.pk,
                "first_person_id": first,
                "second_person_id": second,
            },
        )

    def list_url(self):
        return reverse("phone:conversation_list", kwargs={"case_id": self.case.pk})

    def test_local_sms_estimator_needs_current_edit_access(self):
        url = reverse("phone:sms_estimate", args=[self.case.pk])
        for role in ("owner", "editor"):
            self.login(role)
            self.assertContains(self.client.get(self.list_url()), url)
            page = self.client.get(
                url, {"page": "3", "instagram_page": "2", "body": "hidden-marker"}
            )
            self.assertContains(page, "Estimate SMS cost")
            self.assertContains(page, self.list_url() + "?page=3&amp;instagram_page=2")
            self.assertNotContains(page, "hidden-marker")
            self.assertIn("no-store", page["Cache-Control"])
            self.assertEqual(self.client.post(url).status_code, 405)
            foreign = reverse("phone:sms_estimate", args=[self.other_case.pk])
            self.assertEqual(self.client.get(foreign).status_code, 404)
        self.login("viewer")
        self.assertNotContains(self.client.get(self.list_url()), url)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)

    def compare_url(self, first=None, second=None):
        return reverse(
            "phone:conversation_compare_pane",
            args=(
                self.case.pk,
                (first or self.person).pk,
                (second or self.correspondent).pk,
            ),
        )

    def test_finding_source_row_matches_the_export_its_link_opens(self):
        self.login("viewer")
        message = self.message()
        primary = self.context(message, self.document(pk=UUID(int=1)), row=2)
        self.context(
            message, self.document(pk=UUID(int=2)), row=18, linked_existing=True
        )
        source = Source(str(message.pk), "text-message", message)
        citation = {"id": source.id, "url": source.url}
        _add_import_rows(self.case, {"sources": [citation]}, {source.id: source})
        detail = self.client.get(citation["url"])
        self.assertEqual(detail.context["communication_context"], primary)
        self.assertEqual(citation["import_row"], primary.source_row)

    def test_adjacent_transcript_page_omits_full_date_controls(self):
        self.login("viewer")
        message = self.message(occurred_at=datetime(2026, 11, 10, 12, tzinfo=UTC))
        url = self.reader_url()
        self.assertContains(self.client.get(url), "Jump to date")
        with patch(
            "phone.conversation_views.transcript_days", side_effect=AssertionError
        ):
            response = self.client.get(
                url, {"page": 1}, headers={"X-Pandect-Conversation-Page": "1"}
            )
        self.assertContains(response, f'data-message-key="{message.pk}"')
        self.assertContains(response, "data-conversation-revision")
        self.assertNotContains(response, "Jump to date")
        self.assertNotContains(response, "<html")

    def test_comparison_matches_nearest_time_across_pages_with_stable_ties(self):
        when = datetime(2026, 11, 12, 10, tzinfo=UTC)
        for minute in range(53):
            self.message(occurred_at=when - timedelta(minutes=60 - minute))
        earlier = self.message(id=UUID(int=11), occurred_at=when - timedelta(minutes=2))
        self.message(id=UUID(int=12), occurred_at=earlier.occurred_at)
        later = self.message(occurred_at=when + timedelta(minutes=2))
        self.message()
        self.message(recipient=self.third_person, occurred_at=when)
        archived = self.message(
            occurred_at=when,
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.login("viewer")
        for offset, expected in (
            (-2, earlier),
            (0, earlier),
            (1, later),
            (2, later),
            (60, later),
        ):
            with self.subTest(minutes=offset):
                result = self.client.get(
                    self.compare_url(),
                    {"at": (when + timedelta(minutes=offset)).isoformat()},
                )
                self.assertEqual(result.context["match_id"], expected.pk)
                self.assertEqual(result.context["match_kind"], "time")
                page = result.context["page_obj"]
                self.assertEqual(page.number, 2)
                self.assertEqual(page.paginator.count, 57)
                self.assertIn(expected, page)
                self.assertNotIn(archived, page)
        oldest = self.client.get(
            self.compare_url(), {"at": (when - timedelta(days=1)).isoformat()}
        )
        self.assertEqual(oldest.context["match_id"], oldest.context["page_obj"][0].pk)
        self.assertEqual(len(oldest.context["page_obj"]), 50)

    def test_comparison_calendar_date_uses_source_precision_and_display_timezone(self):
        midnight = datetime(2026, 1, 5, 0, tzinfo=UTC)
        date_only = self.message(occurred_at=midnight)
        self.context(date_only, self.document(), raw_timestamp="2026-W02-1")
        self.message()
        self.login("viewer")
        self.client.cookies["pandect_timezone"] = "America/Toronto"
        url = self.compare_url()
        day = {"day": "2026-01-05"}
        timed = {"at": midnight.isoformat(), **day}
        for params in (day, timed):
            result = self.client.get(url, params)
            self.assertEqual(result.context["match_id"], date_only.pk)
            self.assertEqual(result.context["match_kind"], "day")
        empty = self.client.get(url, {"day": "2026-01-04"})
        self.assertIsNone(empty.context["match_id"])
        self.assertEqual(empty.context["match_kind"], "none")
        actual = self.message(occurred_at=midnight + timedelta(minutes=1))
        for params, kind in ((timed, "time"), ({"day": "2026-01-04"}, "day")):
            result = self.client.get(url, params)
            self.assertEqual(result.context["match_id"], actual.pk)
            self.assertEqual(result.context["match_kind"], kind)
        for params in ({"day": "bad"}, {"at": "2026-01-05T14:00"}, {"focus": "bad"}):
            self.assertEqual(self.client.get(url, params).status_code, 400)

    def test_comparison_date_picker_combines_both_complete_active_transcripts(self):
        start = datetime(2026, 11, 10, 17, tzinfo=UTC)
        for minute in range(50):
            self.message(occurred_at=start + timedelta(minutes=minute))
        self.message(occurred_at=start + timedelta(days=1))
        # The same local day is present in both pairs, while the date-only
        # import keeps its own calendar day despite its stored midnight.
        self.message(
            recipient=self.third_person,
            occurred_at=datetime(2026, 11, 12, 1, tzinfo=UTC),
        )
        dated = self.message(
            recipient=self.third_person, occurred_at=datetime(2026, 11, 13, tzinfo=UTC)
        )
        self.context(dated, self.document(), raw_timestamp="20261113")
        self.message(recipient=self.third_person)
        self.message(
            recipient=self.third_person,
            occurred_at=start + timedelta(days=5),
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.message(
            sender=self.third_person,
            recipient=self.correspondent,
            occurred_at=start + timedelta(days=6),
        )
        other = self.message(
            case=self.other_case,
            sender=self.foreign_person,
            recipient=self.foreign_person,
            uploaded_by=self.users["outsider"],
            occurred_at=start + timedelta(days=7),
        )
        self.login("viewer")
        self.client.cookies["pandect_timezone"] = "America/Toronto"
        pair = f"{self.third_person.pk},{self.person.pk}"
        response = self.client.get(self.reader_url(), {"compare": pair})
        self.assertEqual(response.context["page_obj"].number, 1)
        compare = response.context["compare_day_form"]
        self.assertEqual(compare["day"].id_for_label, "compare_day")
        self.assertFalse(compare.is_bound)
        self.assertEqual(
            list(compare.fields["day"].widget.choices),
            [
                ("", "Choose a date"),
                ("2026-11-10", "10 Nov 2026"),
                ("2026-11-11", "11 Nov 2026"),
                ("2026-11-13", "13 Nov 2026"),
            ],
        )
        self.assertEqual(
            [
                value
                for value, _ in response.context["day_form"]
                .fields["day"]
                .widget.choices
            ],
            ["", "2026-11-10", "2026-11-11"],
        )
        for invalid in (
            "bad",
            f"{self.person.pk},{self.correspondent.pk}",
            f"{other.sender_id},{other.recipient_id}",
        ):
            with self.subTest(pair=invalid):
                self.assertIsNone(
                    self.client.get(self.reader_url(), {"compare": invalid}).context[
                        "compare_day_form"
                    ]
                )
        self.login("outsider")
        self.assertEqual(
            self.client.get(self.reader_url(), {"compare": pair}).status_code, 404
        )

    def test_comparison_pane_scroll_does_not_fetch_all_date_choices(self):
        row = self.message(occurred_at=timezone.now())
        self.login("viewer")
        with patch("phone.conversation_views.transcript_days") as get_days:
            response = self.client.get(
                self.compare_url(), {"day": row.occurred_at.date().isoformat()}
            )
        self.assertEqual(response.status_code, 200)
        get_days.assert_not_called()

    def test_comparison_focus_resolves_copies_and_checks_revision_and_case_access(self):
        instant = timezone.now()
        first = self.message(id=UUID(int=1), occurred_at=instant)
        copy = self.message(id=UUID(int=2), occurred_at=instant)
        self.context(first, self.document(title="Synthetic first export"))
        self.context(copy, self.document(title="Synthetic second export"))
        foreign_pair_message = self.message(recipient=self.third_person)
        url = self.compare_url()
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            result = self.client.get(url, {"focus": copy.pk})
            self.assertEqual(result.context["match_kind"], "focus")
            self.assertEqual(result.context["match_id"], first.pk)
            rows = result.context["page_obj"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].copy_count, 2)
            self.assertEqual(
                rows[0].imported_source.source_document.title, "Synthetic first export"
            )
        self.assertEqual(
            self.client.get(url, {"focus": foreign_pair_message.pk}).status_code, 404
        )
        self.assertEqual(
            self.client.get(self.compare_url(second=self.foreign_person)).status_code,
            404,
        )
        self.assertEqual(self.client.post(url).status_code, 405)
        revision = result.context["conversation_revision"]
        self.assertEqual(
            self.client.get(url, {"revision": revision, "page": 1}).status_code, 200
        )
        TextMessageEvidence.objects.filter(pk=copy.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.assertEqual(
            self.client.get(
                url, {"revision": revision, "at": instant.isoformat()}
            ).status_code,
            409,
        )
        self.assertEqual(self.client.get(url, {"focus": copy.pk}).status_code, 404)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(url, {"revision": revision}).status_code, 404)
        self.login("outsider")
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_group_messages_open_as_evidence_and_stay_out_of_pair_tools(self):
        export = self.document()
        message = self.message(
            recipient=None, group_source=export, body="Geocaching expedition"
        )
        self.context(
            message,
            export,
            source_context={"raw_fields": {"Chat Session": "Weekend group"}},
        )
        url = reverse(
            "core:evidence:detail", args=(self.case.pk, "text-message", message.pk)
        )
        self.client.force_login(self.users["owner"])
        detail = self.client.get(url)
        self.assertContains(detail, "Group chat")
        self.assertContains(detail, "Weekend group")
        self.assertContains(detail, "View retained CSV")
        self.assertNotContains(detail, "View in conversation")
        self.assertEqual(
            self.client.get(self.list_url()).context["page_obj"].object_list, []
        )
        with self.assertRaisesMessage(AnalysisError, "direct_messages_required"):
            start_run(
                self.users["owner"],
                self.case.pk,
                "sessions",
                [{"kind": "text-message", "id": str(message.pk)}],
            )

    def test_current_members_can_read_and_revocation_and_superuser_do_not_bypass(self):
        message = self.message()
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            self.assertContains(self.client.get(self.list_url()), "Blair")
            self.assertContains(self.client.get(self.reader_url()), message.body)
            self.assertEqual(self.client.post(self.reader_url()).status_code, 405)
        self.login("viewer")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(self.reader_url()).status_code, 404)
        outsider = self.users["outsider"]
        outsider.is_superuser = True
        outsider.save(update_fields=["is_superuser"])
        self.login("outsider")
        for url in (self.list_url(), self.reader_url()):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_unordered_pairs_and_self_messages_exclude_archives(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        first = self.message(occurred_at=instant)
        reverse_direction = self.message(
            sender=self.correspondent,
            recipient=self.person,
            occurred_at=instant + timedelta(seconds=30),
        )
        second = self.message(
            sender=self.correspondent,
            recipient=self.person,
            occurred_at=instant + timedelta(minutes=1),
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.context(first, self.document(title="First export"))
        self.context(second, self.document(title="Overlapping export"))
        own = self.message(recipient=self.person, title="Self message")
        self.login("viewer")
        response = self.client.get(self.list_url())
        pairs = list(response.context["page_obj"])
        self.assertEqual(sorted(row["message_count"] for row in pairs), [1, 2])
        response = self.client.get(self.reader_url())
        self.assertEqual(
            [row.pk for row in response.context["page_obj"]],
            [first.pk, reverse_direction.pk],
        )
        self.assertContains(response, "First export")
        self.assertNotContains(response, "Overlapping export")
        self.assertNotContains(response, own.title)
        self.assertIsNone(response.context["selected_message"])
        self.assertEqual(
            self.client.get(self.reader_url(), {"message": second.pk}).status_code,
            404,
        )
        archived_url = self.url("detail", second, kind="text-message")
        self.assertNotContains(self.client.get(archived_url), "View in conversation")
        self_pair = self.client.get(self.reader_url(self.person, self.person))
        self.assertEqual([row.pk for row in self_pair.context["page_obj"]], [own.pk])

    def test_message_inspector_preloads_details_and_deep_links_to_one_message(self):
        export = self.document()
        first = self.message(
            title="First retained message",
            occurred_at=datetime(2026, 11, 10, 12, tzinfo=UTC),
        )
        second = self.message(title="Second retained message")
        self.context(
            first,
            export,
            row=1,
            native_thread_id="shared-thread",
            reply_to_id="source-message-2",
        )
        self.context(second, export, row=2, native_thread_id="shared-thread")
        self.login("viewer")
        response = self.client.get(self.reader_url())
        self.assertIsNone(response.context["selected_message"])
        for message in (first, second):
            self.assertContains(response, f"message={message.pk}")
            self.assertContains(
                response, self.url("detail", message, kind="text-message")
            )
        linked = self.client.get(
            self.reader_url(),
            {"message": first.pk, "source": export.pk, "list_page": 2},
        )
        self.assertEqual(linked.context["selected_message"].pk, first.pk)
        self.assertContains(linked, "data-selected-message", count=1)
        self.assertContains(linked, "data-message-panel", count=1)
        self.assertNotContains(response, "data-selected-message")
        for text in (
            first.body,
            "Reported sender",
            "Reported recipient",
            "Sent at",
            "Open evidence",
            "Message source",
            "View source metadata",
            export.title,
            "Row 1",
        ):
            self.assertContains(linked, text)
        for native_detail in (
            "source-message-1",
            "source-message-2",
            "shared-thread",
            'id="native-thread"',
            'id="native-replies"',
            "<dd>Read</dd>",
            "Not supplied",
        ):
            self.assertNotContains(response, native_detail)
            self.assertNotContains(linked, native_detail)
        self.assertNotContains(linked, "<dd>Active</dd>", html=True)
        source_url = linked.context["selected_message"].source_info_url
        self.assertContains(linked, f'href="{escape(source_url)}"')
        parsed_source = urlsplit(source_url)
        self.assertEqual(
            parsed_source.path, self.url("detail", first, kind="text-message")
        )
        self.assertEqual(parsed_source.fragment, "imported-source-context")
        self.assertEqual(
            parse_qs(parsed_source.query),
            {
                "conversation_list_page": ["2"],
                "info": ["1"],
            },
        )
        evidence = self.client.get(source_url)
        self.assertTrue(evidence.context["info_open"])
        self.assertContains(evidence, f'id="{parsed_source.fragment}"')
        self.assertContains(evidence, 'id="native-thread"')
        self.assertContains(evidence, 'id="native-replies"')
        self.assertContains(evidence, "source-message-1")
        self.assertContains(evidence, "source-message-2")
        self.assertContains(evidence, "shared-thread")
        self.assertContains(evidence, "<dd>Read</dd>", html=True)
        self.assertEqual(
            [
                context.message_id
                for context in evidence.context["native_reply_candidates"]
            ],
            [second.pk],
        )
        self.assertEqual(
            {
                context.message_id
                for context in evidence.context["native_thread_messages"]
            },
            {first.pk, second.pk},
        )

    def test_jump_to_date_uses_display_timezone_and_keeps_the_full_timeline(self):
        midnight = datetime(2026, 11, 11, 5, tzinfo=UTC)
        earlier = [
            self.message(occurred_at=midnight - timedelta(minutes=52 - number))
            for number in range(52)
        ]
        target = self.message(occurred_at=midnight)
        later = self.message(occurred_at=midnight + timedelta(days=2))
        unknown = self.message()
        self.message(
            occurred_at=midnight + timedelta(days=3),
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.message(
            occurred_at=midnight + timedelta(days=4), recipient=self.third_person
        )
        self.message(
            case=self.other_case,
            sender=self.foreign_person,
            recipient=self.foreign_person,
            uploaded_by=self.users["outsider"],
            occurred_at=midnight + timedelta(days=5),
        )
        self.login("viewer")
        self.client.cookies["pandect_timezone"] = "America/Toronto"
        initial = self.client.get(self.reader_url())
        self.assertEqual(initial.context["page_obj"].number, 1)
        choices = initial.context["day_form"].fields["day"].widget.choices
        self.assertEqual(
            [value for value, _ in choices],
            ["", "2026-11-10", "2026-11-11", "2026-11-13"],
        )
        result = self.client.get(self.reader_url(), {"day": "2026-11-11"})
        page = result.context["page_obj"]
        self.assertEqual(page.number, 2)
        self.assertEqual(page.paginator.count, 55)
        self.assertEqual(list(page), [*earlier[50:], target, later, unknown])
        self.assertIsNone(result.context["selected_message"])
        self.assertContains(
            result,
            'data-conversation-day="2026-11-11" id="conversation-day-result"',
        )
        self.assertContains(result, 'href="?page=1"')
        no_match = self.client.get(self.reader_url(), {"day": "2026-11-14", "page": 2})
        self.assertEqual(list(no_match.context["page_obj"]), list(page))
        self.assertContains(no_match, "No messages were recorded on that date.")
        invalid = self.client.get(self.reader_url(), {"day": "2026-02-30"})
        self.assertContains(invalid, "Enter a valid date.")

        self.login("outsider")
        self.assertEqual(
            self.client.get(self.reader_url(), {"day": "2026-11-11"}).status_code, 404
        )

    def test_search_matches_literal_bodies_in_the_retained_timeline(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        query = "crate%_<b>"
        metadata_only = self.message(title=query, occurred_at=instant)
        wildcard_only = self.message(
            body="crateXY<b>", occurred_at=instant + timedelta(minutes=1)
        )
        first = self.message(
            id=UUID(int=1),
            body="Load CRATE%_<b> beside crate%_<b>.",
            occurred_at=instant + timedelta(minutes=2),
        )
        copy = self.message(
            id=UUID(int=2), body=first.body, occurred_at=first.occurred_at
        )
        self.context(first, self.document(title="First export"))
        self.context(copy, self.document(title="Second export"))
        self.message(
            body="Retained crate%_<b>.",
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.message(recipient=self.third_person, body=query)
        self.message(
            case=self.other_case,
            sender=self.foreign_person,
            recipient=self.foreign_person,
            uploaded_by=self.users["outsider"],
            body=query,
        )
        self.login("viewer")

        reader = self.reader_url()
        first_match = self.client.get(reader, {"q": f"  {query}  "})
        self.assertContains(first_match, "Match 1 of 1")
        self.assertContains(first_match, '<mark id="conversation-search-result"')
        self.assertContains(first_match, ">CRATE%_&lt;b&gt;</mark>")
        self.assertNotContains(first_match, ">CRATE%_<b></mark>")
        self.assertContains(first_match, "<mark", count=1)
        self.assertIsNone(first_match.context["selected_message"])
        self.assertEqual(
            list(first_match.context["page_obj"]),
            [metadata_only, wildcard_only, first],
        )
        self.assertNotContains(first_match, "Retained crate")
        self.assertContains(first_match, '#conversation-search-result"')

        selected_copy = self.client.get(reader, {"q": query, "message": copy.pk})
        self.assertEqual(selected_copy.context["selected_message"].pk, copy.pk)
        self.assertContains(selected_copy, "<mark>CRATE%_&lt;b&gt;</mark>")
        self.assertContains(selected_copy, "Match 1 of 1")

        self.login("outsider")
        self.assertEqual(self.client.get(reader, {"q": query}).status_code, 404)

    def test_search_highlights_the_occurrence_matched_by_postgresql(self):
        message = self.message(body="K first, K second.")
        # Collation can change which letter matches. Use the same occurrence as
        # PostgreSQL even when Python's case folding would highlight another.
        position = (
            TextMessageEvidence.objects.filter(pk=message.pk)
            .annotate(position=message_match_position("K"))
            .values_list("position", flat=True)
            .get()
        )
        self.login("viewer")

        response = self.client.get(self.reader_url(), {"q": "K"})

        self.assertContains(response, '<mark id="conversation-search-result"')
        self.assertContains(response, f">{message.body[position - 1]}</mark>")

    def test_search_reaches_later_unindexed_matches_with_external_ai_enabled(self):
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        messages = [
            self.message(
                body=f"Meet at the north gate, note {number}.",
                occurred_at=instant + timedelta(minutes=number),
            )
            for number in range(51)
        ]
        self.login("viewer")

        with patch("core.case_search.hosted.hits") as hosted_hits:
            response = self.client.get(
                self.reader_url(), {"q": "north gate", "match": 51}
            )
        hosted_hits.assert_not_called()
        self.assertContains(response, "Match 51 of 51")
        self.assertContains(response, ">north gate</mark>")
        self.assertEqual(response.context["match_message"].pk, messages[-1].pk)
        self.assertEqual(response.context["page_obj"].number, 2)

    def test_search_reports_no_matches_and_overlong_queries(self):
        original = self.message(body="This phrase is missing a word.")
        self.login("viewer")
        reader = self.reader_url()
        missing = self.client.get(reader, {"q": "missing phrase"})
        self.assertContains(missing, "No matching messages.")
        self.assertContains(missing, 'value="missing phrase"')
        self.assertEqual(list(missing.context["page_obj"]), [original])

        overlong = self.client.get(reader, {"q": "x" * 201})
        self.assertContains(overlong, "at most 200 characters")
        self.assertEqual(list(overlong.context["page_obj"]), [original])

    def test_time_order_ties_unknowns_and_deep_links_beyond_first_page(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        messages = [
            self.message(
                id=UUID(int=1000 + number),
                occurred_at=instant + timedelta(minutes=number // 2),
                title=f"Timed message {number}",
            )
            for number in range(52)
        ]
        earlier_unknown = self.message(id=UUID(int=1500), title="Earlier unknown")
        unknown = self.message(id=UUID(int=2000), title="Time unknown")
        self.login("viewer")
        response = self.client.get(self.reader_url())
        self.assertEqual(
            [row.pk for row in response.context["page_obj"]],
            [row.pk for row in messages[:50]],
        )
        response = self.client.get(
            self.reader_url(), {"message": messages[51].pk, "page": 1}
        )
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertEqual(response.context["selected_message"].pk, messages[51].pk)
        self.assertEqual(
            [row.pk for row in response.context["page_obj"]],
            [messages[50].pk, messages[51].pk, earlier_unknown.pk, unknown.pk],
        )
        self.assertContains(response, f'id="message-{messages[51].pk}"')
        self.assertContains(response, "Time not recorded")
        response = self.client.get(self.reader_url(), {"message": unknown.pk})
        self.assertEqual(response.context["selected_message"].pk, unknown.pk)
        response = self.client.get(self.reader_url(), {"page": 2})
        self.assertIsNone(response.context["selected_message"])

    def test_import_between_rank_and_page_keeps_requested_message_selected(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        messages = [
            self.message(
                occurred_at=instant + timedelta(minutes=number),
                title=f"Retained message {number}",
            )
            for number in range(50)
        ]
        target = messages[-1]
        original_get_page = Paginator.get_page
        inserted = False

        def import_before_page_read(paginator, number):
            nonlocal inserted
            if not inserted:
                inserted = True
                self.message(
                    occurred_at=instant - timedelta(minutes=1),
                    title="Earlier message published during navigation",
                )
            return original_get_page(paginator, number)

        self.login("viewer")
        with patch(
            "phone.conversation_views.Paginator.get_page",
            autospec=True,
            side_effect=import_before_page_read,
        ):
            response = self.client.get(self.reader_url(), {"message": target.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertEqual(response.context["selected_message"].pk, target.pk)
        self.assertEqual([row.pk for row in response.context["page_obj"]], [target.pk])
        self.assertContains(response, f'id="message-{target.pk}"')
        self.assertIn(str(target.pk), response.context["selected_message"].evidence_url)

    def test_selected_message_removed_before_page_read_returns_not_found(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        self.message(occurred_at=instant, title="Earlier retained message")
        target = self.message(
            occurred_at=instant + timedelta(minutes=1), title="Requested message"
        )
        self.message(
            occurred_at=instant + timedelta(minutes=2), title="Later retained message"
        )
        original_get_page = Paginator.get_page
        removed = False

        def remove_before_page_read(paginator, number):
            nonlocal removed
            if not removed:
                removed = True
                TextMessageEvidence.objects.filter(pk=target.pk).delete()
            return original_get_page(paginator, number)

        self.login("viewer")
        with patch(
            "phone.conversation_views.Paginator.get_page",
            autospec=True,
            side_effect=remove_before_page_read,
        ):
            response = self.client.get(self.reader_url(), {"message": target.pk})
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, "Open evidence", status_code=404)

    def test_old_export_links_open_all_sources_and_preserve_original_metadata(self):
        export = self.document()
        first = self.message(title="From selected export")
        self.context(first, export, reply_to_id="unresolved-reference")
        other = self.message(title="From another export")
        self.context(other, self.document(title="Other export"))
        manual = self.message(title="Entered individually")
        self.login("viewer")
        response = self.client.get(
            self.reader_url(), {"source": export.pk, "message": other.pk}
        )
        self.assertEqual(
            {row.pk for row in response.context["page_obj"]},
            {first.pk, other.pk, manual.pk},
        )
        self.assertEqual(response.context["selected_message"].pk, other.pk)
        self.assertNotContains(response, "Apply filter")
        self.assertNotContains(response, "unresolved-reference")
        evidence = self.client.get(
            self.url("detail", first, kind="text-message"), {"info": "1"}
        )
        self.assertContains(evidence, "Unresolved: no matching native ID")

    def test_exact_cross_export_copies_share_a_row_and_open_each_original(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        for minute in range(50):
            self.message(occurred_at=instant - timedelta(minutes=minute + 1))
        left, right = (
            self.document(title="First export"),
            self.document(title="Second export"),
        )
        first = self.message(id=UUID(int=1), occurred_at=instant)
        other = self.message(
            id=UUID(int=2),
            occurred_at=instant,
        )
        self.context(first, left, row=3, native_message_id="copied-id")
        self.context(other, right, row=7, native_message_id="copied-id")
        self.login("viewer")
        reader = self.reader_url()
        page = self.client.get(reader, {"page": 2})
        self.assertEqual(page.context["page_obj"].paginator.count, 51)
        listing = self.client.get(self.list_url())
        self.assertEqual(listing.context["page_obj"][0]["message_count"], 52)
        self.assertContains(
            page, "52 active message records grouped into 51 timeline rows"
        )
        self.assertEqual([row.pk for row in page.context["page_obj"]], [first.pk])
        self.assertContains(page, "Show 2 retained copies")
        self.assertNotContains(page, "Second export · Row 7")
        self.assertContains(page, f"page=2&amp;copies={first.pk}#copies-{first.pk}")
        expanded = self.client.get(reader, {"page": 2, "copies": first.pk})
        self.assertContains(expanded, "Hide 2 retained copies")
        self.assertContains(expanded, "First export · Row 3")
        self.assertContains(expanded, "Second export · Row 7")
        selected = self.client.get(reader, {"message": other.pk})
        actual = selected.context["selected_message"]
        self.assertEqual((actual.pk, actual.timeline_id), (other.pk, first.pk))
        self.assertEqual(selected.context["page_obj"].number, 2)
        self.assertContains(selected, f'id="message-{other.pk}"')
        self.assertContains(selected, f'data-message-key="{first.pk}"')
        self.assertContains(selected, self.url("detail", other, kind="text-message"))
        self.assertContains(selected, "Row 7")
        TextMessageEvidence.objects.filter(pk=other.pk).update(
            is_archived=True,
            archive_changed_by=self.users["owner"],
            archive_changed_at=timezone.now(),
        )
        archived = self.client.get(reader, {"page": 2, "copies": first.pk})
        self.assertNotContains(archived, "Second export · Row 7")
        self.assertNotContains(archived, "retained copies")
        self.assertEqual(
            self.client.get(reader, {"message": other.pk}).status_code, 404
        )

    def test_long_copy_disclosure_paginates_each_source_record(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        copies = []
        for number in range(26):
            message = self.message(id=UUID(int=number + 1), occurred_at=instant)
            self.context(
                message,
                self.document(title=f"Export {number:02}"),
                native_message_id="repeated-across-exports",
            )
            copies.append(message)
        self.login("viewer")
        first = self.client.get(self.reader_url())
        (row,) = first.context["page_obj"]
        self.assertEqual(row.copy_count, 26)
        self.assertNotContains(first, "Export 01")
        opened = self.client.get(self.reader_url(), {"copies": row.timeline_id})
        (open_row,) = opened.context["page_obj"]
        self.assertEqual(len(open_row.copy_page), 25)
        self.assertContains(opened, "Next copies")
        self.assertNotContains(opened, "Export 25")
        second = self.client.get(
            self.reader_url(), {"copies": row.timeline_id, "copy_page": 2}
        )
        (continued,) = second.context["page_obj"]
        self.assertEqual(
            [copy.message_id for copy in continued.copy_page], [copies[-1].pk]
        )
        self.assertContains(second, "Previous copies")
        self.assertContains(second, f"message={copies[-1].pk}")

    def test_ambiguous_or_unconfirmed_cross_export_records_stay_separate(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        first_export, second_export = self.document(), self.document()
        records = [
            (first_export, "repeated", instant, "yes"),
            (first_export, "repeated", instant, "yes"),
            (second_export, "repeated", instant, "yes"),
            (first_export, "conflict", instant, "yes"),
            (second_export, "conflict", instant, "no"),
            (first_export, "", instant, "yes"),
            (second_export, "", instant, "yes"),
            (first_export, "missing time", None, "yes"),
            (second_export, "missing time", None, "yes"),
        ]
        for number, (export, native_id, time, body) in enumerate(records, 1):
            self.context(
                self.message(occurred_at=time, body=body),
                export,
                row=number,
                native_message_id=native_id,
            )
        for export, service in ((first_export, "SMS"), (second_export, "iMessage")):
            self.context(
                self.message(occurred_at=instant, body="identical"),
                export,
                row=100,
                native_message_id="shared-id",
                account_identifiers={"service": service},
            )
        self.login("viewer")
        page = self.client.get(self.reader_url()).context["page_obj"]
        self.assertEqual(len(page), len(records) + 2)
        self.assertTrue(all(row.copy_count == 1 for row in page))

    def test_whatsapp_native_ids_are_distinct_from_legacy_imessage_ids(self):
        instant = datetime(2026, 11, 10, 12, tzinfo=UTC)
        legacy = self.message(id=UUID(int=1), occurred_at=instant)
        self.context(
            legacy,
            self.document(title="iMessage export"),
            native_message_id="shared-id",
            parser_version=IMESSAGE_PARSER_VERSION,
        )
        first_export = self.document(title="First WhatsApp export")
        second_export = self.document(title="Second WhatsApp export")
        for number, export, native_id, source_row in (
            (2, first_export, "shared-id", 1),
            (3, first_export, "wa-id", 2),
            (4, second_export, "wa-id", 1),
        ):
            self.context(
                self.message(id=UUID(int=number), occurred_at=instant),
                export,
                row=source_row,
                native_message_id=native_id,
                parser_version=WHATSAPP_PARSER_VERSION,
                account_identifiers={"service": "WhatsApp"},
            )

        self.login("viewer")
        page = self.client.get(self.reader_url()).context["page_obj"]
        self.assertEqual(
            [(row.pk.int, row.copy_count) for row in page], [(1, 1), (2, 1), (3, 2)]
        )
        selected = self.client.get(self.reader_url(), {"message": UUID(int=2)})
        self.assertEqual(selected.context["selected_message"].timeline_id.int, 2)
        self.assertContains(selected, "First WhatsApp export")

    def test_message_evidence_roundtrip_preserves_list_and_exact_target(self):
        export = self.document()
        messages = []
        for number in range(52):
            message = self.message(
                occurred_at=datetime(2026, 11, 10, 12, tzinfo=UTC)
                + timedelta(minutes=number)
            )
            self.context(message, export, row=number + 1)
            messages.append(message)
        self.login("viewer")
        response = self.client.get(
            self.reader_url(),
            {"source": export.pk, "message": messages[-1].pk, "list_page": 2},
        )
        evidence_url = response.context["selected_message"].evidence_url
        self.assertNotIn("conversation_source", parse_qs(urlsplit(evidence_url).query))
        self.assertEqual(
            parse_qs(urlsplit(evidence_url).query)["conversation_list_page"], ["2"]
        )
        evidence = self.client.get(evidence_url)
        self.assertContains(evidence, "View in conversation")
        selected_url = evidence.context["conversation_url"]
        params = parse_qs(urlsplit(selected_url).query)
        self.assertNotIn("source", params)
        self.assertEqual(params["message"], [str(messages[-1].pk)])
        self.assertEqual(params["list_page"], ["2"])
        self.assertEqual(urlsplit(selected_url).fragment, f"message-{messages[-1].pk}")
        returned = self.client.get(selected_url)
        self.assertEqual(returned.context["page_obj"].number, 2)
        self.assertEqual(returned.context["selected_message"].pk, messages[-1].pk)
        self.assertEqual(
            returned.context["conversation_list_url"], self.list_url() + "?page=2"
        )
        match = self.client.get(
            self.reader_url(), {"q": "Preserved", "match": 52, "list_page": 2}
        )
        row = match.context["page_obj"][-1]
        source = self.client.get(row.evidence_url)
        self.assertContains(source, "Back to conversation match")
        resumed = self.client.get(source.context["citation_back_url"])
        self.assertEqual(resumed.context["search_params"]["q"], "Preserved")
        self.assertEqual(resumed.context["search_params"]["match"], 52)
        self.assertEqual(resumed.context["selected_message"].pk, row.pk)
        focused_url = conversation_url(self.case, messages[-1], open_details=False)
        focused = self.client.get(focused_url)
        self.assertEqual(focused.context["page_obj"].number, 2)
        self.assertIsNone(focused.context["selected_message"])
        self.assertContains(focused, f'id="{urlsplit(focused_url).fragment}"')
        self.assertEqual(
            self.client.get(self.reader_url(), {"focus": uuid4()}).status_code, 404
        )

    def test_reversed_pair_redirect_preserves_reader_and_list_context(self):
        message = self.message()
        export = self.document()
        self.context(message, export)
        first, second = sorted((self.person.pk, self.correspondent.pk))
        reversed_url = reverse(
            "phone:conversation_detail",
            kwargs={
                "case_id": self.case.pk,
                "first_person_id": second,
                "second_person_id": first,
            },
        )
        self.login("viewer")
        response = self.client.get(
            reversed_url,
            {"source": export.pk, "page": 2, "message": message.pk, "list_page": 3},
        )
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response["Location"])
        self.assertEqual(location.path, self.reader_url())
        self.assertEqual(
            parse_qs(location.query),
            {
                "page": ["2"],
                "message": [str(message.pk)],
                "list_page": ["3"],
            },
        )
        followed = self.client.get(response["Location"])
        self.assertEqual(followed.context["selected_message"].pk, message.pk)
        self.assertEqual(followed.context["page_obj"].number, 1)
        self.assertEqual(followed.context["list_page"], 3)

    def test_cross_case_invalid_and_inconsistent_relations_are_not_exposed(self):
        good = self.message(title="Visible message")
        corrupt = self.message(title="Corrupt participant")
        TextMessageEvidence.objects.filter(pk=corrupt.pk).update(
            recipient=self.foreign_person
        )
        other_pair = self.message(recipient=self.third_person, title="Different pair")
        foreign_export = self.document(
            case=self.other_case, title="Foreign retained export"
        )
        export = self.document(title="Corrupt context source")
        context = self.context(good, export)
        CommunicationContext.objects.filter(pk=context.pk).update(
            source_document=foreign_export
        )
        self.login("viewer")
        response = self.client.get(self.list_url())
        self.assertEqual(
            sum(row["message_count"] for row in response.context["page_obj"]), 2
        )
        response = self.client.get(self.reader_url())
        self.assertEqual([row.pk for row in response.context["page_obj"]], [good.pk])
        self.assertNotContains(response, foreign_export.title)
        self.assertNotContains(response, export.title)
        self.assertIsNone(list(response.context["page_obj"])[0].imported_source)
        for params in (
            {"message": corrupt.pk},
            {"message": other_pair.pk},
            {"message": uuid4()},
            {"message": "invalid"},
        ):
            self.assertEqual(
                self.client.get(self.reader_url(), params).status_code, 404
            )
        self.assertEqual(
            self.client.get(self.reader_url(second=self.foreign_person)).status_code,
            404,
        )

        evidence_url = self.url("detail", good, kind="text-message")
        for value in ("invalid", str(foreign_export.pk)):
            self.assertEqual(
                self.client.get(
                    evidence_url, {"conversation_source": value}
                ).status_code,
                200,
            )

    def test_oversized_body_is_clipped_but_deep_literal_search_and_original_work(self):
        unsafe = "<script>alert('untrusted')</script>"
        phrase = "Meet [here]+ at noon?"
        tail = "Synthetic content visible only in the full original."
        body = f"{unsafe}\n{'é' * 3500}\n{phrase}\n{'a' * 4000}\n{tail}"
        message = self.message(body=body)
        self.login("viewer")
        response = self.client.get(self.reader_url())
        row = response.context["page_obj"].object_list[0]
        self.assertIn("body", row.get_deferred_fields())
        self.assertEqual(row.body_preview, body[:MESSAGE_PREVIEW_LENGTH])
        self.assertContains(response, escape(unsafe))
        self.assertNotContains(response, unsafe)
        self.assertNotContains(response, tail)
        self.assertContains(response, "Read full original")
        original = self.url("detail", message, kind="text-message")
        self.assertContains(response, f'href="{original}"')

        response = self.client.get(
            self.reader_url(), {"q": phrase.lower(), "message": str(message.pk)}
        )
        inspected = response.context["selected_message"]
        self.assertEqual(response.context["match_page"].paginator.count, 1)
        self.assertEqual(len(inspected.body_preview), MESSAGE_PREVIEW_LENGTH)
        self.assertIn(phrase, inspected.body_preview)
        self.assertContains(response, f">{phrase}</mark>")
        self.assertContains(response, "Message excerpt")
        self.assertNotContains(response, tail)
        self.assertContains(self.client.get(original), tail)

    def test_date_only_transcript_uses_source_day_when_display_timezone_differs(self):
        message = self.message(occurred_at=datetime(2026, 1, 5, 0, tzinfo=UTC))
        self.context(message, self.document(), raw_timestamp="2026-W02-1")
        self.login("viewer")
        with timezone.override("America/Toronto"):
            listing = self.client.get(self.list_url())
            self.assertContains(
                listing, '<time datetime="2026-01-05">5 Jan 2026</time> · Date only'
            )
            self.assertNotContains(listing, "19:00:00")
            previous = self.client.get(self.reader_url(), {"day": "2026-01-04"})
            day = self.client.get(self.reader_url(), {"day": "2026-01-05"})
            panel = self.client.get(self.reader_url(), {"message": str(message.pk)})
        self.assertTrue(previous.context["day_not_found"])
        self.assertEqual(day.context["day_message"].pk, message.pk)
        self.assertContains(
            day, '<option value="2026-01-05" selected>5 Jan 2026</option>'
        )
        self.assertNotContains(day, '<option value="2026-01-04"')
        self.assertContains(day, "Monday, 5 January 2026")
        self.assertContains(day, "Time not recorded")
        self.assertContains(panel, '<time datetime="2026-01-05">5 Jan 2026</time>')
        for response in (previous, day, panel):
            self.assertNotContains(response, "19:00:00")

    def test_daily_counts_and_drilldown_share_the_case_reporting_day(self):
        self.case.reporting_timezone = "America/Toronto"
        self.case.save(update_fields=["reporting_timezone"])
        late = self.message(
            occurred_at=datetime(2026, 1, 6, 4, 59, tzinfo=UTC),
            body="Late planning message in Toronto",
        )
        date_only = self.message(
            occurred_at=datetime(2026, 1, 5, 0, tzinfo=UTC),
            sender=self.correspondent,
            recipient=self.person,
            body="Recorded as the fifth without a time",
        )
        self.context(date_only, self.document(), raw_timestamp="2026-W02-1")
        self.message(
            occurred_at=datetime(2026, 1, 7, 5, tzinfo=UTC),
            body="Another reporting day",
        )
        self.message(body="No reported date")
        self.login("viewer")
        self.client.cookies["pandect_timezone"] = "Europe/London"
        daily = self.client.get(self.reader_url(), {"tab": "daily", "list_page": 2})
        rows = {row["day"].isoformat(): row for row in daily.context["page_obj"]}
        self.assertEqual(set(rows), {"2026-01-05", "2026-01-06", "2026-01-07"})
        self.assertEqual(
            (rows["2026-01-05"]["first_count"], rows["2026-01-05"]["second_count"]),
            (1, 1),
        )
        self.assertEqual(rows["2026-01-06"]["status"], "empty")
        self.assertContains(daily, "Reporting timezone America/Toronto")
        self.assertContains(daily, "1 message without a recorded date")
        self.assertContains(daily, "No recorded messages.")
        self.assertContains(
            daily, "tab=daily&amp;list_page=2&amp;day=2026-01-05&amp;return_page=1"
        )
        day = self.client.get(
            self.reader_url(), {"tab": "daily", "day": "2026-01-05", "list_page": 2}
        )
        self.assertEqual(
            {row.pk for row in day.context["page_obj"]}, {late.pk, date_only.pk}
        )
        self.assertContains(day, "23:59:00 EST")
        self.assertContains(day, "Time not recorded")
        self.assertContains(day, late.body)
        self.assertContains(day, date_only.body)
        self.assertNotContains(day, "Another reporting day")
        self.assertNotContains(day, "No reported date")

    def test_daily_breakdown_and_retry_enforce_current_case_access(self):
        self.message(occurred_at=datetime(2026, 1, 5, tzinfo=UTC))
        first, second = sorted((self.person.pk, self.correspondent.pk))
        retry_url = reverse(
            "phone:retry_conversation_day", args=(self.case.pk, first, second)
        )
        for role in ("owner", "editor", "viewer"):
            with self.subTest(role=role):
                self.login(role)
                response = self.client.get(self.reader_url(), {"tab": "daily"})
                self.assertContains(response, "Daily breakdown")

        self.assertEqual(self.client.get(retry_url).status_code, 405)
        self.assertEqual(
            self.client.post(retry_url, {"day": "2026-01-05"}).status_code, 403
        )
        self.assertEqual(
            self.client.get(
                self.reader_url(self.person, self.foreign_person), {"tab": "daily"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                self.reader_url(self.person, self.person), {"tab": "daily"}
            ).status_code,
            404,
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for role in ("viewer", "outsider"):
            self.login(role)
            self.assertEqual(
                self.client.get(
                    self.reader_url(), {"tab": "daily", "day": "2026-01-05"}
                ).status_code,
                404,
            )

    def test_daily_retry_keeps_the_selected_overview_page(self):
        self.login("editor")
        first, second = sorted((self.person.pk, self.correspondent.pk))
        retry_url = reverse(
            "phone:retry_conversation_day", args=(self.case.pk, second, first)
        )
        with patch(
            "phone.conversation_views.retry_daily_analysis", return_value=True
        ) as retry:
            response = self.client.post(
                retry_url, {"day": "2026-01-05", "page": 2, "list_page": 3}
            )
        self.assertRedirects(
            response,
            self.reader_url() + "?tab=daily&page=2&list_page=3#daily-2026-01-05",
            fetch_redirect_response=False,
        )
        self.assertEqual(retry.call_args.args[0].pk, self.users["editor"].pk)
        self.assertEqual(
            tuple(person.pk for person in retry.call_args.args[2:4]), (first, second)
        )

    def test_empty_conversations_and_database_pagination_bound_rows_and_queries(self):
        self.login("viewer")
        response = self.client.get(self.list_url())
        self.assertEqual(list(response.context["page_obj"]), [])
        first = self.message()
        export = self.document()
        self.context(first, export)
        with CaptureQueriesContext(connection) as one:
            response = self.client.get(self.reader_url())
        self.assertNotContains(response, "Jump to date")
        for number in range(1, 54):
            self.context(self.message(), export, row=number + 1)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.reader_url())
        self.assertEqual(len(response.context["page_obj"]), 50)
        self.assertLessEqual(
            len(many), len(one) + 2, "Conversation queries grew per message"
        )
        for number in range(26):
            person = Person.objects.create(
                case=self.case, first_name=f"Person {number}"
            )
            self.message(recipient=person)
        response = self.client.get(self.list_url())
        self.assertEqual(len(response.context["page_obj"]), 25)
        self.assertEqual(response.context["page_obj"].paginator.count, 27)
        second_page = self.client.get(self.list_url(), {"page": 2})
        row = list(second_page.context["page_obj"])[0]
        self.assertEqual(parse_qs(urlsplit(row["url"]).query)["list_page"], ["2"])
        reader = self.client.get(row["url"])
        self.assertEqual(
            reader.context["conversation_list_url"], self.list_url() + "?page=2"
        )
        self.assertContains(reader, f'href="{self.list_url()}?page=2"')
