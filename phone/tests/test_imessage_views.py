"""Reviewed source intake never creates people or messages before publication."""

import csv
import io
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.import_checks import imported_sources
from core.analysis.source_resolution import resolve_inputs
from core.analysis.sources import Source
from core.analysis.worker import process_run
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence_chat import corpus
from core.evidence_chat.checkpoints import source_row
from core.evidence_chat.corpus_navigation import linked_materials
from core.models import (
    AnalysisResult,
    AnalysisRun,
    CaseAnalysisBatch,
    ChatTurn,
    EvidenceChat,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchSource,
)
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.analysis.deterministic.conversations import conversation_sessions
from phone.analysis.deterministic.imessage import (
    HEADERS,
    WHATSAPP_HEADERS,
    iter_import_rows,
)
from phone.imessage_forms import IMessageUploadForm
from phone.imessage_imports import confirm_import, start_preview
from phone.message_csv import WHATSAPP_PARSER_VERSION
from phone.models import CommunicationContext, TextMessageEvidence

SYNTHETIC_MESSAGE_GATEWAY = {
    "account": "a" * 32,
    "gateway": "synthetic-message-analysis",
    "gateway_token": "synthetic-gateway-secret",
    "workers_token": "synthetic-workers-secret",
    "text_provider": "workers-ai",
    "models": {"text": "@cf/test/text-model"},
    "timeout": 8,
    "max_request_bytes": 100_000,
    "max_response_bytes": 100_000,
}
SYNTHETIC_MESSAGE_LOCAL = {
    "text": {
        "url": "http://private-text.test:11434",
        "model": "qwen3.5:9b",
        "sha256": "a" * 64,
        "runtime": "ollama@0.40.11",
        "context_tokens": 32768,
    },
    "timeout": 120,
    "max_request_bytes": 8388608,
    "max_response_bytes": 2097152,
    "max_output_tokens": 4096,
}


def message_csv(*rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=HEADERS)
    writer.writeheader()
    for index, values in enumerate(
        rows or ({}, {"Type": "Outgoing", "Sender ID": "", "Sender Name": ""})
    ):
        writer.writerow(
            dict.fromkeys(HEADERS, "")
            | {
                "Chat Session": "Synthetic correspondent",
                "Message ID": f"message-{index}",
                "Message Date": "2026-07-29 21:23:10",
                "Service": "iMessage",
                "Type": "Incoming",
                "Sender ID": "17055550100",
                "Sender Name": "Synthetic correspondent",
                "Text": "  Original café\r\nmessage.  ",
            }
            | values
        )
    return stream.getvalue().encode("utf-8")


def whatsapp_csv(*rows, headers=WHATSAPP_HEADERS):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=headers)
    writer.writeheader()
    for index, values in enumerate(
        rows
        or (
            {},
            {
                "Type": "Outgoing",
                "Sender ID": "",
                "Sender Name": "",
                "Text": "WhatsApp reply",
                "Replying to": "wa-0",
                "Message Date": "2026-07-29 21:24:10",
            },
        )
    ):
        writer.writerow(
            dict.fromkeys(WHATSAPP_HEADERS, "")
            | {
                "Chat Session": "Synthetic correspondent",
                "Message ID": f"wa-{index}",
                "Message Date": "2026-07-29 21:23:10",
                "Type": "Incoming",
                "Sender ID": "17055550100",
                "Sender Name": "Synthetic correspondent",
                "Text": "  Original WhatsApp message, café\r\ncontinued.  ",
            }
            | values
        )
    return stream.getvalue().encode("utf-8-sig")


class IMessageImportViewTests(EvidenceViewTestMixin, TestCase):
    def upload_url(self, case=None):
        return reverse("phone:imessage_upload", args=[(case or self.case).pk])

    def review_url(self, run, case=None):
        return reverse("phone:imessage_review", args=[(case or self.case).pk, run.pk])

    def prepare(self, content=None, **parameters):
        self.login("owner")
        content = message_csv() if content is None else content
        response = self.client.post(
            self.upload_url(),
            {
                "submission_id": str(uuid4()),
                "timezone": "America/Toronto",
                "confirm_timezone": "on",
                "file": SimpleUploadedFile(
                    "messages.csv", content, content_type="text/csv"
                ),
                **parameters,
            },
        )
        self.assertEqual(response.status_code, 302)
        run = AnalysisRun.objects.get(pk=response.url.rstrip("/").rsplit("/", 1)[-1])
        process_run(run.pk)
        run.refresh_from_db()
        return run

    def new_people(self):
        return {
            "account-person": "create",
            "account-first_name": "Export account",
            "correspondent-person": "create",
            "correspondent-first_name": "Correspondent",
            "correspondent-phone_number": "17055550100",
            "direct_chat": "on",
            "confirm": "on",
        }

    def test_overlapping_export_adds_only_new_messages_and_exposes_both_sources(self):
        shared = {"Message ID": "shared", "Text": "A shared message"}
        first_csv = message_csv(shared)
        first_preview = self.prepare(first_csv, title="First export")
        first = self.client.post(self.review_url(first_preview), self.new_people())
        self.assertEqual(first.status_code, 302)
        process_run(first.url.rstrip("/").rsplit("/", 1)[-1])
        message = TextMessageEvidence.objects.get()
        primary = message.communication_context

        second_csv = message_csv(
            {
                "Message ID": "new",
                "Message Date": "2026-07-29 23:40:00",
                "Text": "A new message",
                "Replying to": "shared",
            },
            shared | {"Status": "Read"},
        )
        second_preview = self.prepare(second_csv, title="Second export")
        people = {
            "account-person": str(message.recipient_id),
            "correspondent-person": str(message.sender_id),
            "direct_chat": "on",
            "confirm": "on",
        }
        response = self.client.post(self.review_url(second_preview), people)
        self.assertEqual(response.status_code, 302)
        run_id = response.url.rstrip("/").rsplit("/", 1)[-1]
        self.assertNotEqual(process_run(run_id), "processing_failed")
        final = AnalysisRun.objects.get(pk=run_id)
        self.assertEqual(final.status, "complete", final.error_code)
        metrics = final.result.data["metrics"]
        self.assertEqual((metrics["created_rows"], metrics["linked_rows"]), (1, 1))
        self.assertEqual(TextMessageEvidence.objects.count(), 2)
        linked = message.source_contexts.get(linked_existing=True)
        self.assertEqual(linked.source_row, 3)
        self.assertEqual(linked.source_context["raw_fields"]["Status"], "Read")
        self.assertEqual(linked.import_run, final)
        self.assertEqual(message.source_contexts.count(), 2)
        self.assertEqual(message.communication_context, primary)
        for source, expected in ((primary, first_csv), (linked, second_csv)):
            with source.source_document.file.open("rb") as original:
                self.assertEqual(original.read(), expected)

        _, automatic = imported_sources(self.case, {"type": "messages", "id": run_id})
        self.assertEqual(
            list(automatic.values_list("body", flat=True)), ["A new message"]
        )
        reply = automatic.get()
        session = conversation_sessions(
            [Source(str(item.pk), "text-message", item) for item in (message, reply)],
            {"gap_minutes": 60},
        )
        self.assertEqual(len(session["items"]), 1)
        locators = {
            locator["pk"]: locator
            for locator in corpus.discover(
                self.case, False, original_kinds=["text-message"], review=True
            )
        }
        for item, expected in ((message, reply), (reply, message)):
            related = linked_materials(
                self.case, locators[str(item.pk)], "reply", through=None, filters={}
            )
            self.assertIn(
                str(expected.pk), [material.locator["pk"] for material in related]
            )
        before_link = linked.created_at - timedelta(microseconds=1)
        related = linked_materials(
            self.case,
            locators[str(message.pk)],
            "reply",
            through=before_link,
            filters={},
        )
        self.assertNotIn(
            str(reply.pk), [material.locator["pk"] for material in related]
        )
        self.login("viewer")
        completed = self.client.get(response.url)
        self.assertContains(completed, "1 existing message linked to this export")
        self.assertContains(completed, f"?source_context={linked.pk}")
        detail_url = reverse(
            "core:evidence:detail", args=(self.case.pk, "text-message", message.pk)
        )
        source_details = self.client.get(detail_url, {"source_context": linked.pk})
        self.assertContains(source_details, "First export · Row 2")
        self.assertContains(source_details, "Second export · Row 3")
        self.assertContains(source_details, "Retained export: Second export")

        owner = self.users["owner"]
        owner.is_superuser = True
        owner.save(update_fields=["is_superuser"])
        turns = []
        for original in (message, reply):
            turn = ChatTurn.objects.create(
                case=self.case,
                chat=EvidenceChat.objects.create(
                    case=self.case, created_by=owner, title="Synthetic chat"
                ),
                asked_by=owner,
                question="Which export supplied this message?",
                ordinal=1,
                submission_id=uuid4(),
            )
            source_row(turn, locators[str(original.pk)], "context").save()
            turns.append(turn.pk)
        index = HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=uuid4(),
            account="synthetic",
            namespace="test",
        )
        indexed = HostedSearchSource.objects.create(
            index=index,
            surface="original",
            kind="text-message",
            source_key=message.pk,
            dirty=False,
        )
        receipt = HostedSearchItem.objects.create(
            source=indexed,
            version="a" * 64,
            digest="b" * 64,
            start=0,
            length=12,
            status="completed",
            available_at=message.created_at,
            event_start=message.occurred_at,
            event_end=message.occurred_at,
        )
        TextMessageEvidence.objects.filter(pk=message.pk).update(
            source_description="Investigator's source description"
        )
        custom = plan_deletion(primary.source_document, "document")
        self.assertFalse(custom.blocker)
        self.assertNotIn(message.pk, custom.clear_source_descriptions)
        TextMessageEvidence.objects.filter(pk=message.pk).update(
            source_description=message.source_description
        )
        plan = plan_deletion(primary.source_document, "document")
        self.assertFalse(plan.blocker)
        self.assertEqual(plan.message_source_updates, [(message.pk, linked.pk)])
        self.assertIn(
            ("Refresh hosted passage", str(receipt.pk)),
            [(entry["action"], entry["id"]) for entry in plan.entries],
        )
        execute_deletion(plan, owner)
        message.refresh_from_db()
        indexed.refresh_from_db()
        self.assertTrue(indexed.dirty)
        self.assertEqual(message.source_description, "")
        self.assertEqual(message.communication_context, linked)
        self.assertEqual(message.source_contexts.count(), 1)
        self.assertEqual(TextMessageEvidence.objects.count(), 2)
        self.assertEqual(list(ChatTurn.objects.values_list("pk", flat=True)), turns[1:])
        self.assertEqual(automatic.count(), 1)
        execute_deletion(plan_deletion(linked.source_document, "document"), owner)
        self.assertFalse(TextMessageEvidence.objects.exists())

    def test_upload_retains_exact_csv_and_retries_without_duplicates(self):
        self.login("owner")
        raw = message_csv()
        submission = str(uuid4())

        def payload(content=raw):
            return {
                "submission_id": submission,
                "timezone": "America/Toronto",
                "confirm_timezone": "on",
                "file": SimpleUploadedFile(
                    "messages.csv", content, content_type="text/csv"
                ),
            }

        before = Person.objects.count()
        first = self.client.post(self.upload_url(), payload())
        second = self.client.post(self.upload_url(), payload())
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.url, first.url)
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        self.assertEqual(AnalysisRun.objects.count(), 1)
        document = DocumentEvidence.objects.get()
        with document.file.open("rb") as retained:
            self.assertEqual(retained.read(), raw)
        self.assertEqual(Person.objects.count(), before)
        self.assertFalse(TextMessageEvidence.objects.exists())
        conflict = self.client.post(
            self.upload_url(), payload(message_csv({"Text": "Changed"}))
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        self.login("editor")
        editor = self.client.post(self.upload_url(), payload())
        self.assertEqual(editor.status_code, 302)
        self.assertNotEqual(editor.url, first.url)
        self.assertEqual(self.client.post(self.upload_url(), payload()).url, editor.url)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        other_case = self.client.post(self.upload_url(self.other_case), payload())
        self.assertEqual(other_case.status_code, 302)
        self.assertNotEqual(other_case.url, editor.url)
        self.assertEqual(DocumentEvidence.objects.count(), 3)
        self.assertEqual(AnalysisRun.objects.count(), 3)

    def test_csv_import_streaming_limit_does_not_reduce_ordinary_uploads(self):
        self.login("owner")
        raw = message_csv()
        with (
            patch("phone.message_csv.MAX_FILE_BYTES", len(raw) - 1),
            self.settings(PANDECT_MAX_FILE_BYTES=2 * len(raw)),
        ):
            page = self.client.get(self.upload_url())
            self.assertEqual(page.context["max_bytes"], len(raw) - 1)
            rejected = self.client.post(
                self.upload_url(),
                {
                    "submission_id": str(uuid4()),
                    "timezone": "UTC",
                    "confirm_timezone": "on",
                    "file": SimpleUploadedFile("messages.csv", raw),
                },
            )
            self.assertEqual(rejected.status_code, 400)
            self.assertTrue(rejected.wsgi_request.evidence_upload_too_large)
            self.assertFalse(DocumentEvidence.objects.exists())
            self.assertFalse(AnalysisRun.objects.exists())
            self.assertFalse(list(self.media_root.rglob("*")))
            accepted = self.client.post(
                self.url("create"),
                self.payload("document", file=SimpleUploadedFile("messages.csv", raw)),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(accepted.status_code, 201)
        self.assertEqual(DocumentEvidence.objects.get().byte_size, len(raw))

    def test_intake_form_rejects_large_uploaded_and_retained_csv(self):
        raw = message_csv()
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained CSV",
            file=SimpleUploadedFile("messages.csv", raw),
        )
        with patch("phone.message_csv.MAX_FILE_BYTES", len(raw) - 1):
            for field, value in (
                ("file", SimpleUploadedFile("messages.csv", raw)),
                ("document", str(document.pk)),
            ):
                with self.subTest(field=field):
                    form = IMessageUploadForm(
                        {
                            "submission_id": str(uuid4()),
                            "timezone": "UTC",
                            "confirm_timezone": "on",
                            **({field: value} if field == "document" else {}),
                        },
                        {field: value} if field == "file" else None,
                        case=self.case,
                    )
                    self.assertFalse(form.is_valid())
                    self.assertIn(field, form.errors)

    def test_intake_service_rejects_large_sources_before_hashing_or_queueing(self):
        raw = message_csv()
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained CSV",
            file=SimpleUploadedFile("messages.csv", raw),
        )
        with (
            patch("phone.message_csv.MAX_FILE_BYTES", len(raw) - 1),
            patch("phone.imessage_imports.file_integrity") as integrity,
            patch("phone.imessage_imports.start_run") as queue,
        ):
            for source in (
                {"file": SimpleUploadedFile("messages.csv", raw)},
                {"document": document},
            ):
                with self.subTest(source=next(iter(source))):
                    with self.assertRaises(AnalysisError) as raised:
                        start_preview(
                            self.users["owner"],
                            self.case.pk,
                            source | {"submission_id": uuid4(), "timezone": "UTC"},
                        )
                    self.assertEqual(raised.exception.code, "imessage_import_limit")
            integrity.assert_not_called()
            queue.assert_not_called()
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        self.assertFalse(AnalysisRun.objects.exists())

    def test_review_and_confirm_create_people_only_in_worker_and_bind_choices(self):
        preview = self.prepare()
        self.assertEqual(preview.status, "complete", preview.error_code)
        before = Person.objects.count()
        response = self.client.get(self.review_url(preview))
        self.assertContains(response, "2 ready")
        self.assertContains(response, "17055550100")
        self.assertContains(response, "Message preview")
        self.assertContains(response, "Retained excerpts from the first 2 source rows")
        self.assertLess(
            response.content.index(b'id="imessage-preview-heading"'),
            response.content.index(b'name="account-person"'),
        )
        self.assertFalse(TextMessageEvidence.objects.exists())
        first = self.client.post(self.review_url(preview), self.new_people())
        second = self.client.post(self.review_url(preview), self.new_people())
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.url, first.url)
        self.assertEqual(Person.objects.count(), before)
        final = AnalysisRun.objects.get(parameters__phase="import")
        self.assertEqual(final.previous_run_id, preview.pk)
        self.assertNotIn("analysis", final.parameters)
        changed = self.client.post(
            self.review_url(preview),
            self.new_people() | {"account-first_name": "Changed"},
        )
        self.assertEqual(changed.status_code, 409)
        self.assertContains(changed, "already used", status_code=409)
        with self.settings(PANDECT_LOCAL_AI=SYNTHETIC_MESSAGE_LOCAL):
            changed_mode = self.client.post(
                self.review_url(preview),
                self.new_people() | {"mode": "ai"},
            )
        self.assertEqual(changed_mode.url, first.url)
        self.login("editor")
        already_confirmed = self.client.post(
            self.review_url(preview), self.new_people()
        )
        self.assertContains(
            already_confirmed, "already has a confirmed import", status_code=409
        )
        final.refresh_from_db()
        self.assertNotIn("analysis", final.parameters)
        self.assertEqual(
            AnalysisRun.objects.filter(parameters__phase="import").count(), 1
        )
        process_run(final.pk)
        final.refresh_from_db()
        self.assertEqual(final.status, "complete", final.error_code)
        self.assertEqual(Person.objects.count(), before + 2)
        self.assertEqual(TextMessageEvidence.objects.count(), 2)
        self.assertEqual(CommunicationContext.objects.count(), 2)
        self.assertContains(
            self.client.get(self.review_url(final)), "Messages imported"
        )

    def test_csv_preview_shows_interpretation_only_for_source_times(self):
        preview = self.prepare(
            message_csv(
                {"Message Date": "2026-11-01"},
                {"Message Date": "2026-11-01T01:30:00-04:00"},
            )
        )
        self.client.cookies["pandect_timezone"] = "America/Toronto"
        page = self.client.get(self.review_url(preview))
        self.assertContains(page, "Your display time", count=1)
        self.assertContains(page, "01 Nov 2026, 01:30:00 EDT -0400")
        self.assertNotContains(page, "31 Oct 2026")

    def test_import_review_has_no_processing_choices_and_queues_nothing(self):
        preview = self.prepare()
        response = self.client.get(self.review_url(preview))
        self.assertContains(response, "Local checks only.")
        self.assertNotContains(response, 'name="mode"')
        self.assertNotContains(response, 'name="execution_confirmation"')
        self.assertNotContains(response, 'name="external_processing"')
        self.assertFalse(CaseAnalysisBatch.objects.exists())
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )

    def test_whatsapp_review_publishes_original_messages_and_source_context(self):
        headers = WHATSAPP_HEADERS[::-1]
        raw = whatsapp_csv(
            {
                "Sent Date": "2026-07-29 22:23:10",
                "Forwarded": "Yes",
                "Attachment": "image.jpg",
                "Attachment type": "image/jpeg",
                "Attachment info": "Synthetic caption metadata",
            },
            {
                "Type": "Outgoing",
                "Sender ID": "",
                "Sender Name": "",
                "Message Date": "2026-07-29 21:24:10",
                "Replying to": "wa-0",
                "Text": "WhatsApp reply",
            },
            {
                "Type": "Notification",
                "Sender ID": "",
                "Sender Name": "",
                "Text": "Synthetic system notice",
            },
            {"Text": "", "Attachment": "unfetched.jpg"},
            {"Text": "Outside the selected date", "Message Date": "2026-07-30 00:00"},
            headers=headers,
        )
        preview = self.prepare(raw, start_date="2026-07-29", end_date="2026-07-29")
        self.assertEqual(preview.status, "partial", preview.error_code)
        self.assertEqual(
            preview.result.data["metrics"],
            {
                "source_rows": 5,
                "ready_rows": 2,
                "unresolved_rows": 2,
                "date_excluded_rows": 1,
            },
        )
        self.assertFalse(TextMessageEvidence.objects.exists())
        self.assertFalse(CaseAnalysisBatch.objects.exists())
        self.assertContains(self.client.get(self.review_url(preview)), "WhatsApp CSV")
        excluded = self.client.get(self.review_url(preview), {"rows": "excluded"})
        self.assertContains(excluded, "System notification")
        self.assertContains(excluded, "No message text")
        self.assertContains(excluded, "Outside the selected date")

        confirmed = self.client.post(self.review_url(preview), self.new_people())
        replay = self.client.post(self.review_url(preview), self.new_people())
        self.assertEqual(confirmed.status_code, 302)
        self.assertEqual(replay.url, confirmed.url)
        final = AnalysisRun.objects.get(parameters__phase="import")
        process_run(final.pk)
        final.refresh_from_db()
        self.assertEqual(final.status, "partial", final.error_code)
        batch = CaseAnalysisBatch.objects.get(scope__id=str(final.pk))
        _, messages = imported_sources(self.case, batch.scope)
        self.assertEqual(messages.count(), 2)
        incoming, outgoing = messages.select_related("communication_context").order_by(
            "occurred_at"
        )
        self.assertEqual(
            incoming.body, "  Original WhatsApp message, café\r\ncontinued.  "
        )
        self.assertEqual(
            incoming.occurred_at, datetime(2026, 7, 30, 1, 23, 10, tzinfo=UTC)
        )
        self.assertEqual(incoming.sender_id, outgoing.recipient_id)
        self.assertEqual(incoming.recipient_id, outgoing.sender_id)
        context = incoming.communication_context
        self.assertEqual(context.source_row, 2)
        record = raw.decode("utf-8-sig")[context.source_start : context.source_end]
        self.assertEqual(
            next(csv.reader(io.StringIO(record)))[headers.index("Text")],
            incoming.body,
        )
        self.assertEqual(context.parser_version, WHATSAPP_PARSER_VERSION)
        self.assertEqual(context.native_message_id, "wa-0")
        self.assertEqual(context.native_thread_id, "")
        self.assertEqual(context.account_identifiers["service"], "WhatsApp")
        self.assertEqual(context.source_context["raw_fields"]["Forwarded"], "Yes")
        self.assertEqual(
            context.source_context["raw_fields"]["Sent Date"], "2026-07-29 22:23:10"
        )
        self.assertEqual(context.attachments[0]["info"], "Synthetic caption metadata")
        self.assertEqual(outgoing.communication_context.reply_to_id, "wa-0")
        with context.source_document.file.open("rb") as original:
            self.assertEqual(original.read(), raw)

        complete = self.client.get(confirmed.url)
        conversation_url = complete.context["conversation_url"]
        self.assertContains(complete, "View conversation")

        repeated, _ = start_preview(
            self.users["owner"],
            self.case.pk,
            {
                "submission_id": uuid4(),
                "document": context.source_document,
                "timezone": "America/Toronto",
                "start_date": date(2026, 7, 29),
                "end_date": date(2026, 7, 29),
            },
        )
        process_run(repeated.pk)
        repeated_import, _ = confirm_import(
            self.users["owner"],
            self.case.pk,
            repeated.pk,
            {
                "account": {"id": str(outgoing.sender_id), "create": None},
                "correspondent": {"id": str(incoming.sender_id), "create": None},
            },
        )
        process_run(repeated_import.pk)
        repeated_import.refresh_from_db()
        repeat_metrics = repeated_import.result.data["metrics"]
        self.assertEqual(repeat_metrics["reused_rows"], 2)
        self.assertEqual(repeat_metrics["created_rows"], 0)
        self.assertEqual(TextMessageEvidence.objects.count(), 2)
        self.assertEqual(CaseAnalysisBatch.objects.count(), 1)

        self.login("viewer")
        conversation = self.client.get(conversation_url)
        self.assertContains(conversation, "Original WhatsApp message, café")
        self.assertContains(conversation, "WhatsApp reply")
        self.assertContains(conversation, "· Row 2")
        self.login("outsider")
        self.assertEqual(self.client.get(conversation_url).status_code, 404)

    def test_whatsapp_group_review_requires_each_sender_and_publishes_evidence(self):
        preview = self.prepare(
            whatsapp_csv(
                {"Sender Name": "First contact", "Text": "First group message"},
                {
                    "Sender ID": "17055550101",
                    "Sender Name": "Second contact",
                    "Text": "Second group message",
                },
                {"Type": "Outgoing", "Sender ID": "", "Text": "Group reply"},
                {"Sender ID": "", "Sender Name": "Unknown", "Text": "Unattributed"},
            )
        )
        self.assertEqual(preview.status, "partial", preview.error_code)
        review_url = self.review_url(preview)
        with CaptureQueriesContext(connection) as queries:
            review = self.client.get(review_url)
        roster = f"FROM {connection.ops.quote_name(Person._meta.db_table)}"
        self.assertEqual(sum(roster in item["sql"] for item in queries), 1)
        self.assertContains(review, "Group chat")
        self.assertContains(review, "WhatsApp CSV")
        self.assertContains(review, "First contact")
        self.assertContains(review, "Second contact")
        self.assertContains(review, 'name="group_chat"')
        self.assertNotContains(review, 'name="direct_chat"')
        self.assertContains(
            self.client.get(review_url, {"rows": "excluded"}),
            "Incoming group message has no Sender ID.",
        )
        self.assertFalse(TextMessageEvidence.objects.exists())
        first_key, second_key = [
            sender["key"] for sender in preview.result.data["imessage"]["senders"]
        ]
        foreign = Person.objects.create(case=self.other_case, first_name="Foreign")
        confirmed_people = {
            "group_chat": "on",
            "confirm": "on",
            "account-person": str(self.person.pk),
            f"{first_key}-person": "create",
            f"{first_key}-first_name": "First sender",
            f"{second_key}-person": "create",
            f"{second_key}-first_name": "Second sender",
        }
        invalid = self.client.post(
            review_url, confirmed_people | {f"{second_key}-person": str(foreign.pk)}
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )
        before = Person.objects.count()
        confirmation = self.client.post(review_url, confirmed_people)
        self.assertEqual(confirmation.status_code, 302)
        self.assertEqual(Person.objects.count(), before)
        final = AnalysisRun.objects.get(parameters__phase="import")
        self.assertNotEqual(
            final.parameters["people"][first_key]["id"],
            final.parameters["people"][second_key]["id"],
        )
        process_run(final.pk)
        final.refresh_from_db()
        self.assertEqual(final.status, "partial", final.error_code)
        document = DocumentEvidence.objects.get()
        messages = self.client.get(confirmation.url)
        self.assertContains(messages, "Retained messages · 3")
        self.assertContains(messages, "View retained message")
        self.assertNotContains(messages, "View conversation")
        self.assertContains(messages, self.url("detail", document, kind="document"))
        self.assertEqual(
            list(
                TextMessageEvidence.objects.order_by(
                    "communication_context__source_row"
                ).values_list("sender__first_name", "recipient_id", "group_source_id")
            ),
            [
                ("First sender", None, document.pk),
                ("Second sender", None, document.pk),
                (self.person.first_name, None, document.pk),
            ],
        )
        batch = CaseAnalysisBatch.objects.get(
            scope__type="messages", scope__id=str(final.pk)
        )
        prepare_case_analysis_batch(batch.pk)
        operations = set(
            AnalysisRun.objects.filter(batch=batch).values_list("operation", flat=True)
        )
        self.assertIn("entities", operations)
        self.assertFalse(
            operations
            & {"sessions", "session_summaries", "comm_patterns", "conversation_link"}
        )
        self.assertFalse(batch.grouping_requests.exists())
        message_url = messages.context["group_message_url"]
        self.login("viewer")
        self.assertContains(self.client.get(confirmation.url), "View retained message")
        self.assertContains(self.client.get(message_url), "First group message")
        self.login("outsider")
        self.assertEqual(self.client.get(confirmation.url).status_code, 404)
        self.assertEqual(self.client.get(message_url).status_code, 404)

    def test_group_result_includes_reused_rows_only_from_the_confirmed_range(self):
        preview = self.prepare(
            message_csv(
                {"Chat Session": "Synthetic group", "Text": "Earlier"},
                {
                    "Chat Session": "Synthetic group",
                    "Message Date": "2026-07-31 03:30:00+00:00",
                    "Text": "Reused nearby",
                },
                {
                    "Chat Session": "Synthetic group",
                    "Message Date": "2026-07-31 03:40:00+00:00",
                    "Text": "é" * 20,
                },
                {
                    "Chat Session": "Synthetic group",
                    "Message Date": "2026-07-31 04:00:00+00:00",
                    "Sender ID": "17055550101",
                    "Text": "New nearby",
                },
            ),
            end_date="2026-07-30",
        )
        sender_key = preview.result.data["imessage"]["senders"][0]["key"]
        self.assertContains(self.client.get(self.review_url(preview)), "Group chat")
        initial_confirmation = {
            "group_chat": "on",
            "confirm": "on",
            f"{sender_key}-person": str(self.person.pk),
            "account-person": "create",
            "account-first_name": "Unused account",
        }
        response = self.client.post(self.review_url(preview), initial_confirmation)
        self.assertEqual(response.status_code, 302)
        initial_run = AnalysisRun.objects.get(parameters__phase="import")
        self.assertNotIn("account", initial_run.parameters["people"])
        process_run(initial_run.pk)
        initial_run.refresh_from_db()
        self.assertIn(
            initial_run.status, ("complete", "partial"), initial_run.error_code
        )
        self.assertFalse(Person.objects.filter(first_name="Unused account").exists())
        document = DocumentEvidence.objects.get()
        other = Person.objects.create(case=self.case, first_name="Second sender")
        owner = self.users["owner"]
        selections = {"17055550100": self.person, "17055550101": other}
        # A July 31 UTC timestamp belongs to July 30 in the export timezone.
        # The narrower review also excludes a row under its lower byte limit.
        for end, byte_limit, expected, created, reused in (
            (
                date(2026, 7, 31),
                6000,
                ["Reused nearby", "é" * 20, "New nearby"],
                1,
                2,
            ),
            (date(2026, 7, 30), 20, ["Reused nearby"], 0, 1),
        ):
            with (
                self.subTest(end=end),
                self.settings(PANDECT_MAX_TEXT_BYTES=byte_limit),
            ):
                selected, _ = start_preview(
                    owner,
                    self.case.pk,
                    {
                        "submission_id": uuid4(),
                        "document": document,
                        "timezone": "America/Toronto",
                        "start_date": date(2026, 7, 30),
                        "end_date": end,
                    },
                )
                process_run(selected.pk)
                selected.refresh_from_db()
                post = {"group_chat": "on", "confirm": "on"} | {
                    f"{sender['key']}-person": str(selections[sender["id"]].pk)
                    for sender in selected.result.data["imessage"]["senders"]
                }
                confirmed = self.client.post(self.review_url(selected), post)
                self.assertEqual(confirmed.status_code, 302)
                final = AnalysisRun.objects.get(previous_run=selected)
                process_run(final.pk)
                final.refresh_from_db()
                self.assertIn(final.status, ("complete", "partial"), final.error_code)
                receipt = self.client.get(confirmed.url)
                self.assertContains(
                    receipt,
                    f"{created} new message{'s' if created != 1 else ''} added"
                    f" · {reused} already retained",
                )
                self.assertEqual(
                    [message.body for message in receipt.context["imported"]], expected
                )
                first = TextMessageEvidence.objects.get(body=expected[0])
                self.assertEqual(
                    receipt.context["group_message_url"],
                    self.url("detail", first, kind="text-message"),
                )
                self.assertEqual(first.communication_context.import_run, initial_run)

        # A later publication of a removed row must not change an older receipt.
        old_url = self.review_url(final)
        original_id = first.pk
        first.delete()
        with self.settings(PANDECT_MAX_TEXT_BYTES=20):
            replacement_preview, _ = start_preview(
                owner,
                self.case.pk,
                {
                    "submission_id": uuid4(),
                    "document": document,
                    "timezone": "America/Toronto",
                    "start_date": date(2026, 7, 30),
                    "end_date": date(2026, 7, 30),
                },
            )
            process_run(replacement_preview.pk)
            replacement_run, _ = confirm_import(
                owner,
                self.case.pk,
                replacement_preview.pk,
                {sender_key: {"id": str(other.pk), "create": None}},
            )
            process_run(replacement_run.pk)
        replacement = TextMessageEvidence.objects.get(body="Reused nearby")
        self.assertNotEqual(replacement.pk, original_id)
        self.assertEqual(replacement.sender, other)
        old_receipt = self.client.get(old_url)
        self.assertEqual(list(old_receipt.context["imported"]), [])
        self.assertNotContains(old_receipt, "View retained message")
        new_receipt = self.client.get(self.review_url(replacement_run))
        self.assertEqual(list(new_receipt.context["imported"]), [replacement])

    def test_whatsapp_rejects_duplicate_headers(self):
        raw = whatsapp_csv().replace(
            b",Attachment type,Attachment info\r\n",
            b",Attachment type,Attachment type\r\n",
            1,
        )
        preview = self.prepare(raw)
        self.assertEqual(preview.status, "failed")
        self.assertEqual(preview.error_code, "imessage_invalid_format")
        self.assertFalse(TextMessageEvidence.objects.exists())

    def test_date_limited_review_only_publishes_and_analyzes_selected_messages(self):
        bounds = {"start_date": "2026-07-29", "end_date": "2026-07-29"}
        raw = message_csv(
            {"Message Date": "2026-07-28 23:59:59", "Text": "Before the range"},
            {"Text": "Selected message"},
            {"Message Date": "2026-07-30 00:00:00", "Text": "After the range"},
        )
        preview = self.prepare(raw, **bounds)
        self.assertEqual(preview.status, "complete", preview.error_code)
        review = self.client.get(self.review_url(preview), {"page": 1})
        self.assertContains(review, "2026-07-29 to 2026-07-29")
        self.assertContains(review, "2 outside date range")
        self.assertContains(review, "Before the range")
        excluded = self.client.get(self.review_url(preview), {"rows": "excluded"})
        self.assertContains(excluded, "Excluded message rows")
        self.assertNotContains(excluded, "Selected message")
        self.assertEqual(
            [item["values"]["source_row"] for item in excluded.context["rows"]],
            [2, 4],
        )
        confirmation = self.client.post(
            self.review_url(preview),
            self.new_people() | {"start_date": "2026-07-28", "end_date": "2026-07-30"},
        )
        final = AnalysisRun.objects.get(parameters__phase="import")
        self.assertRedirects(confirmation, self.review_url(final))
        self.assertEqual({field: final.parameters[field] for field in bounds}, bounds)
        process_run(final.pk)
        final.refresh_from_db()
        self.assertEqual(final.status, "complete", final.error_code)
        message = TextMessageEvidence.objects.get()
        self.assertEqual(message.body, "Selected message")
        self.assertEqual(
            CommunicationContext.objects.get(message=message).source_row, 3
        )
        _, sources = imported_sources(self.case, CaseAnalysisBatch.objects.get().scope)
        self.assertEqual(list(sources.values_list("pk", flat=True)), [message.pk])
        with DocumentEvidence.objects.get().file.open("rb") as retained:
            self.assertEqual(retained.read(), raw)

    def test_reversed_date_range_is_rejected_before_retaining_the_file(self):
        self.login("owner")
        response = self.client.post(
            self.upload_url(),
            {
                "submission_id": str(uuid4()),
                "timezone": "America/Toronto",
                "confirm_timezone": "on",
                "start_date": "2026-07-30",
                "end_date": "2026-07-29",
                "file": SimpleUploadedFile("messages.csv", message_csv()),
            },
        )
        self.assertContains(
            response,
            "The end date must be on or after the start date.",
            status_code=400,
        )
        self.assertEqual(response.context["form"]["start_date"].value(), "2026-07-30")
        self.assertEqual(response.context["form"]["end_date"].value(), "2026-07-29")
        self.assertFalse(DocumentEvidence.objects.exists())
        self.assertFalse(AnalysisRun.objects.exists())

    def test_completed_import_opens_the_currently_published_message(self):
        earlier = self.prepare(
            message_csv(
                {"Text": "Earlier publication"},
                {"Message Date": "2026-07-30 08:00:00", "Text": "New publication"},
            ),
            end_date="2026-07-29",
        )
        document = DocumentEvidence.objects.get()
        other = Person.objects.create(case=self.case, first_name="Correspondent")
        owner = self.users["owner"]
        people = {
            "account": {"id": str(self.person.pk), "create": None},
            "correspondent": {"id": str(other.pk), "create": None},
        }
        final, _ = confirm_import(owner, self.case.pk, earlier.pk, people)
        process_run(final.pk)
        final.refresh_from_db()
        self.assertEqual(final.status, "complete", final.error_code)

        later, _ = start_preview(
            owner,
            self.case.pk,
            {
                "submission_id": uuid4(),
                "document": document,
                "timezone": "America/Toronto",
                "start_date": date(2026, 7, 30),
            },
        )
        process_run(later.pk)
        later.refresh_from_db()
        self.assertEqual(later.status, "complete", later.error_code)
        final, _ = confirm_import(owner, self.case.pk, later.pk, people)
        process_run(final.pk)
        final.refresh_from_db()
        self.assertEqual(final.status, "complete", final.error_code)
        message = TextMessageEvidence.objects.get(body="New publication")
        receipt = self.client.get(self.review_url(final))
        self.assertContains(receipt, f"?focus={message.pk}#message-{message.pk}")
        self.assertContains(receipt, "1 new message added")
        self.client.post(self.url("archive", message, kind="text-message"))
        receipt = self.client.get(self.review_url(final))
        self.assertNotContains(receipt, "View conversation")
        self.assertContains(receipt, self.url("detail", message, kind="text-message"))
        self.assertContains(receipt, "Archived")

    def test_reused_import_opens_message_within_reviewed_export_dates(self):
        preview = self.prepare(
            message_csv(
                {"Message Date": "2026-07-30 01:00:00+00:00", "Text": "Earlier"},
                {"Message Date": "2026-07-31 03:30:00+00:00", "Text": "Selected"},
                {"Message Date": "2026-07-31 04:00:00+00:00", "Text": "Later"},
            )
        )
        document = DocumentEvidence.objects.get()
        owner = self.users["owner"]
        other = Person.objects.create(case=self.case, first_name="Correspondent")
        people = {
            "account": {"id": str(self.person.pk), "create": None},
            "correspondent": {"id": str(other.pk), "create": None},
        }
        final, _ = confirm_import(owner, self.case.pk, preview.pk, people)
        process_run(final.pk)
        self.assertEqual(TextMessageEvidence.objects.count(), 3)

        limited, _ = start_preview(
            owner,
            self.case.pk,
            {
                "submission_id": uuid4(),
                "document": document,
                "timezone": "America/Toronto",
                "start_date": date(2026, 7, 30),
                "end_date": date(2026, 7, 30),
            },
        )
        process_run(limited.pk)
        final, _ = confirm_import(owner, self.case.pk, limited.pk, people)
        process_run(final.pk)
        receipt = self.client.get(self.review_url(final))
        message = TextMessageEvidence.objects.get(body="Selected")
        self.assertContains(receipt, f"?focus={message.pk}#message-{message.pk}")
        self.assertContains(receipt, "0 new messages added · 1 already retained")
        self.assertEqual(TextMessageEvidence.objects.count(), 3)
        self.client.post(self.url("archive", message, kind="text-message"))
        self.assertNotContains(
            self.client.get(self.review_url(final)), "View conversation"
        )

    def test_retained_csv_with_no_matching_dates_cannot_be_confirmed(self):
        self.login("owner")
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained CSV",
            file=SimpleUploadedFile("messages.csv", message_csv()),
        )
        response = self.client.post(
            self.upload_url(),
            {
                "submission_id": str(uuid4()),
                "timezone": "America/Toronto",
                "confirm_timezone": "on",
                "document": str(document.pk),
                "end_date": "2026-07-28",
            },
        )
        preview = AnalysisRun.objects.get(parameters__phase="preview")
        self.assertRedirects(response, self.review_url(preview))
        process_run(preview.pk)
        review = self.client.get(self.review_url(preview))
        self.assertContains(review, "Through 2026-07-28")
        self.assertContains(review, "No messages are ready to import for these dates.")
        self.assertContains(review, f"?document={document.pk}")
        self.assertFalse(review.context["can_confirm"])
        confirmation = self.client.post(self.review_url(preview), self.new_people())
        self.assertEqual(confirmation.status_code, 409)
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )

    @override_settings(
        PANDECT_AI_GATEWAY=SYNTHETIC_MESSAGE_GATEWAY,
        PANDECT_LOCAL_AI=SYNTHETIC_MESSAGE_LOCAL,
    )
    def test_forged_analysis_options_do_not_grant_authorization(self):
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        preview = self.prepare()
        response = self.client.post(
            self.review_url(preview),
            self.new_people()
            | {
                "mode": "both",
                "external_processing": "on",
                "execution_confirmation": "forged",
            },
        )
        self.assertEqual(response.status_code, 302)
        final = AnalysisRun.objects.get(parameters__phase="import")
        self.assertNotIn("analysis", final.parameters)
        self.assertFalse(TextMessageEvidence.objects.exists())
        process_run(final.pk)
        final.refresh_from_db()
        self.assertEqual(final.status, "complete", final.error_code)
        batch = CaseAnalysisBatch.objects.get()
        self.assertEqual(batch.scope["executions"], {})
        review = self.client.get(self.review_url(final))
        self.assertContains(review, "Follow message analysis")
        self.assertNotContains(review, "Selected analysis:")

    def test_existing_people_and_rejected_cross_case_references(self):
        preview = self.prepare()
        other = Person.objects.create(case=self.case, first_name="Other participant")
        foreign = Person.objects.create(
            case=self.other_case, first_name="Foreign participant"
        )
        data = {
            "account-person": str(self.person.pk),
            "account-email": "unfinished draft",
            "correspondent-person": str(foreign.pk),
            "direct_chat": "on",
            "confirm": "on",
        }
        invalid = self.client.post(self.review_url(preview), data)
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )
        before = Person.objects.count()
        self.login("editor")
        good = self.client.post(
            self.review_url(preview),
            data | {"correspondent-person": str(other.pk)},
        )
        self.assertEqual(good.status_code, 302)
        final = AnalysisRun.objects.get(parameters__phase="import")
        process_run(final.pk)
        self.assertEqual(Person.objects.count(), before)
        pairs = set(
            TextMessageEvidence.objects.values_list("sender_id", "recipient_id")
        )
        self.assertEqual(
            pairs, {(self.person.pk, other.pk), (other.pk, self.person.pk)}
        )

    def test_case_roles_viewer_read_and_revocation(self):
        preview = self.prepare()
        self.login("viewer")
        self.assertEqual(self.client.get(self.upload_url()).status_code, 403)
        page = self.client.get(self.review_url(preview))
        self.assertContains(page, "Viewer access")
        self.assertNotContains(page, 'name="account-person"')
        self.assertEqual(
            self.client.post(self.review_url(preview), self.new_people()).status_code,
            403,
        )
        self.login("outsider")
        self.assertEqual(self.client.get(self.review_url(preview)).status_code, 404)
        self.login("editor")
        self.assertEqual(self.client.get(self.review_url(preview)).status_code, 200)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(
            self.client.post(self.review_url(preview), self.new_people()).status_code,
            404,
        )
        self.login("owner")
        self.assertEqual(
            self.client.get(self.review_url(preview, case=self.other_case)).status_code,
            404,
        )

    def test_zero_ready_rows_cannot_create_people_or_confirm(self):
        preview = self.prepare(message_csv({"Text": "", "Attachment": "photo.jpg"}))
        before = Person.objects.count()
        page = self.client.get(self.review_url(preview))
        self.assertNotContains(page, 'name="account-person"')
        self.assertEqual(
            self.client.post(self.review_url(preview), self.new_people()).status_code,
            409,
        )
        self.assertEqual(Person.objects.count(), before)
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )

    def test_retained_exports_are_filtered_paged_and_scoped(self):
        self.login("editor")
        for n in range(26):
            DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["editor"],
                title=f"Message {n}",
                file=SimpleUploadedFile("example.CSV", b"synthetic"),
            )
        for case, owner in ((self.case, "editor"), (self.other_case, "outsider")):
            atypical = DocumentEvidence.objects.create(
                case=case,
                uploaded_by=self.users[owner],
                title="Legacy export",
                file=SimpleUploadedFile("export.dat", b"synthetic"),
            )
        response = self.client.get(self.upload_url())
        self.assertNotContains(response, "Legacy export")
        self.assertEqual(
            response.context["form"].fields["document"].queryset.count(), 25
        )
        response = self.client.get(self.upload_url(), {"document_page": 2})
        self.assertEqual(
            response.context["form"].fields["document"].queryset.count(), 1
        )
        response = self.client.get(
            self.upload_url(), {"document_query": "Legacy", "other_files": "1"}
        )
        self.assertContains(response, "Legacy export", count=1)
        self.assertNotContains(response, str(atypical.pk))

    def test_retained_export_choices_distinguish_identical_titles_and_files(self):
        self.login("editor")
        for extension in ("csv", "html"):
            filename = f"export.{extension}"
            originals = [
                DocumentEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.users["editor"],
                    title="Shared title",
                    source="Case source",
                    file=SimpleUploadedFile(filename, b"synthetic"),
                )
                for _ in range(2)
            ]
            form = IMessageUploadForm(case=self.case, source_format=extension)
            choices = {
                str(key): label for key, label in form.fields["document"].choices
            }
            labels = [choices[str(document.pk)] for document in originals]
            self.assertNotEqual(*labels)
            for document, label in zip(originals, labels, strict=True):
                self.assertEqual(str(document), "Shared title")
                self.assertIn(f"Shared title · {filename} · Case source · Added", label)
                self.assertIn(str(document.pk)[:8], label)

    def test_retained_document_intake_timezone_confirmation_and_safe_context(self):
        preview = self.prepare(
            message_csv({"Reactions": '<script>alert("x")</script>'})
        )
        document = DocumentEvidence.objects.get()
        entry_url = self.upload_url() + f"?document={document.pk}"
        source_url = reverse(
            "core:evidence:detail", args=[self.case.pk, "document", document.pk]
        )
        page = self.client.get(entry_url)
        self.assertEqual(page.context["form"]["document"].value(), document.pk)
        self.assertEqual(page.context["back_url"], source_url)
        invalid = self.client.post(
            entry_url,
            {
                "submission_id": str(uuid4()),
                "document": str(document.pk),
                "timezone": "Unknown/zone",
            },
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("confirm_timezone", invalid.context["form"].errors)
        self.assertIn("timezone", invalid.context["form"].errors)
        self.assertEqual(invalid.context["back_url"], source_url)
        both = self.client.post(
            self.upload_url(),
            {
                "submission_id": str(uuid4()),
                "document": str(document.pk),
                "file": SimpleUploadedFile("another.csv", message_csv()),
                "timezone": "UTC",
                "confirm_timezone": "on",
            },
        )
        self.assertContains(
            both,
            "Upload one CSV or choose one retained document.",
            status_code=400,
        )
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        self.assertEqual(AnalysisRun.objects.count(), 1)
        response = self.client.get(self.review_url(preview) + "?page=1")
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, '<script>alert("x")</script>')
        self.assertEqual(
            self.client.get(self.upload_url() + "?document=invalid").status_code, 404
        )
        foreign = DocumentEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Foreign CSV",
            file=SimpleUploadedFile("foreign.csv", message_csv()),
        )
        self.assertEqual(
            self.client.get(self.upload_url() + f"?document={foreign.pk}").status_code,
            404,
        )

    def test_replacing_an_archived_csv_origin_accepts_an_independent_upload(self):
        self.login("editor")
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Former source",
            file=SimpleUploadedFile(
                "former.csv", message_csv({"Text": "Former message"})
            ),
        )
        entry = self.upload_url() + f"?document={document.pk}"
        self.assertEqual(self.client.get(entry).status_code, 200)
        self.assertEqual(
            self.client.post(
                self.url("archive", document, kind="document")
            ).status_code,
            302,
        )
        self.assertEqual(self.client.get(entry).status_code, 404)
        response = self.client.post(
            entry,
            {
                "submission_id": str(uuid4()),
                "file": SimpleUploadedFile("replacement.csv", message_csv()),
                "timezone": "UTC",
                "confirm_timezone": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        run = AnalysisRun.objects.get(operation="imessage_import")
        self.assertNotEqual(run.inputs[0]["evidence_id"], str(document.pk))

    def test_invalid_confirmation_preserves_draft_and_source_removal_hides_rows(self):
        preview = self.prepare()
        invalid = self.client.post(
            self.review_url(preview),
            self.new_people()
            | {
                "account-first_name": "Preserved draft",
                "account-email": "unfinished draft",
                "confirm": "",
            },
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            invalid.context["account_form"]["first_name"].value(), "Preserved draft"
        )
        self.assertIn("email", invalid.context["account_form"].errors)
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )
        DocumentEvidence.objects.update(case=self.other_case)
        removed = self.client.get(self.review_url(preview))
        self.assertNotContains(removed, "Original café")
        self.assertNotContains(removed, 'name="account-person"')

    def test_changed_source_hash_hides_rows_and_retry_follows_original_preview(self):
        preview = self.prepare()
        self.client.post(self.review_url(preview), self.new_people())
        final = AnalysisRun.objects.get(parameters__phase="import")
        AnalysisRun.objects.filter(pk=final.pk).update(
            status="failed", error_code="source_unavailable"
        )
        failed = self.client.get(self.review_url(final))
        self.assertContains(failed, "?processing=1")
        retried = self.client.post(
            reverse("core:analysis:retry", args=[self.case.pk, final.pk]),
            {
                "submission_id": str(uuid4()),
            },
        )
        self.assertEqual(retried.status_code, 302)
        attempt = AnalysisRun.objects.filter(previous_run=final).get()
        page = self.client.get(self.review_url(attempt))
        self.assertEqual(page.context["preview"].pk, preview.pk)
        self.assertEqual(page.context["run"].pk, attempt.pk)
        DocumentEvidence.objects.update(sha256="0" * 64)
        changed = self.client.get(self.review_url(attempt))
        self.assertNotContains(changed, "Original café")
        self.assertNotContains(changed, 'name="account-person"')

    def test_large_compact_review_has_no_row_cap_and_paginates_source_rows(self):
        raw = message_csv(
            *({"Text": f"Large message {index} " + "." * 4200} for index in range(551))
        )
        self.assertGreater(len(raw), 2 * 1024 * 1024)
        preview = self.prepare(raw)
        self.assertEqual(preview.status, "complete", preview.error_code)
        self.assertEqual(preview.result.data["items"], [])
        self.assertEqual(preview.result.data["metrics"]["source_rows"], 551)
        response = self.client.get(self.review_url(preview) + "?page=23")
        rows = response.context["rows"]
        self.assertEqual(rows.paginator.count, 551)
        self.assertEqual(len(rows.object_list), 1)
        self.assertEqual(rows.object_list[0]["values"]["source_row"], 552)
        self.assertEqual(len(response.context["samples"]), 3)
        self.assertContains(response, "Page 23 of 23")
        self.assertContains(response, "Large message 550")
        self.assertNotContains(response, "Large message 500")

    def test_new_message_list_is_paginated_with_publication_counts(self):
        preview = self.prepare(
            message_csv(*({"Text": f"Message {index}"} for index in range(31)))
        )
        self.client.post(self.review_url(preview), self.new_people())
        final = AnalysisRun.objects.get(parameters__phase="import")
        process_run(final.pk)
        final.refresh_from_db()
        self.assertEqual(final.status, "complete", final.error_code)
        first = self.client.get(self.review_url(final))
        self.assertEqual(first.context["imported"].paginator.count, 31)
        self.assertEqual(len(first.context["imported"].object_list), 25)
        self.assertContains(first, "31 new messages added")
        self.assertContains(first, "View conversation")
        self.assertContains(
            first, '<details class="disclosure" id="imported-messages">'
        )
        self.assertLess(
            first.content.index(b"View conversation"),
            first.content.index(b"Source and import details"),
        )
        self.assertContains(
            self.client.get(first.context["conversation_url"]), "31 messages"
        )
        second = self.client.get(self.review_url(final) + "?messages_page=2")
        self.assertEqual(len(second.context["imported"].object_list), 6)
        self.assertContains(second, "Messages page 2 of 2")
        self.assertContains(
            second, '<details class="disclosure" id="imported-messages" open>'
        )

    def test_legacy_preview_stays_readable_and_requires_a_new_review(self):
        preview = self.prepare()
        data = deepcopy(preview.result.data)
        data["items"] = list(
            iter_import_rows(resolve_inputs(preview, self.case)[0], preview.parameters)
        )
        AnalysisResult.objects.filter(run=preview).update(data=data)
        AnalysisRun.objects.filter(pk=preview.pk).update(method_version="1")
        page = self.client.get(self.review_url(preview))
        self.assertContains(page, "Original café")
        self.assertContains(page, "earlier CSV review is retained for inspection")
        self.assertNotContains(page, 'name="account-person"')
        self.assertEqual(
            self.client.post(self.review_url(preview), self.new_people()).status_code,
            409,
        )
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )

    def test_review_uses_retained_text_limit_and_withholds_changed_file_bytes(self):
        body = "Retained message " * 200
        with self.settings(PANDECT_MAX_TEXT_BYTES=6000):
            preview = self.prepare(message_csv({"Text": body}))
        with self.settings(PANDECT_MAX_TEXT_BYTES=1024):
            page = self.client.get(self.review_url(preview) + "?page=1")
        self.assertEqual(page.context["metrics"]["ready_rows"], 1)
        self.assertEqual(page.context["rows"].object_list[0]["text"], body)
        document = DocumentEvidence.objects.get()
        with document.file.storage.open(document.file.name, "wb") as stream:
            stream.write(message_csv({"Text": "Changed source bytes"}))
        changed = self.client.get(self.review_url(preview) + "?page=1")
        self.assertEqual(changed.context["samples"], [])
        self.assertNotContains(changed, "Retained message")
        self.assertNotContains(changed, "Changed source bytes")
        self.assertNotContains(changed, 'name="account-person"')

    def test_summary_and_progress_never_parse_the_csv(self):
        preview = self.prepare()
        with patch("phone.imessage_views.read_import_page") as read:
            summary = self.client.get(self.review_url(preview))
            self.assertContains(summary, "Retained excerpts")
            self.assertContains(summary, "Review all message rows")
            self.assertEqual(list(summary.context["rows"]), [])
            read.assert_not_called()
        self.client.post(self.review_url(preview), self.new_people())
        final = AnalysisRun.objects.get(parameters__phase="import")
        with (
            patch("phone.imessage_views.preview_source") as source,
            patch("phone.imessage_views.read_import_page") as read,
        ):
            for run in (preview, final):
                response = self.client.get(
                    self.review_url(run) + "?page=1", HTTP_X_PANDECT_LIVE="1"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["X-Pandect-Live"], "1")
                self.assertIn("no-store", response["Cache-Control"])
                self.assertNotContains(response, "Original café")
            source.assert_not_called()
            read.assert_not_called()
        AnalysisRun.objects.filter(pk=final.pk).update(status="complete")
        receipt = "?reviews=messages&history_page=2"
        ready = self.client.get(
            self.review_url(final) + receipt, HTTP_X_PANDECT_LIVE="1"
        )
        self.assertContains(ready, "Open message import")
        self.assertContains(ready, 'data-live-poll="false"')
        self.assertContains(
            ready, self.review_url(final) + "?reviews=messages&amp;history_page=2"
        )
        self.assertContains(ready, "?reviews=messages&amp;page=2#processing-history")

    def test_conversation_origin_survives_preparation_and_publication(self):
        self.login("editor")
        response = self.client.post(
            self.upload_url() + "?from=conversations&list_page=3",
            {
                "submission_id": uuid4(),
                "timezone": "UTC",
                "confirm_timezone": "on",
                "file": SimpleUploadedFile("messages.csv", message_csv()),
            },
        )
        back = reverse(
            "phone:conversation_list", args=[self.case.pk], query={"page": 3}
        )
        self.assertEqual(self.client.get(response.url).context["back_url"], back)
        process_run(AnalysisRun.objects.get().pk)
        review = self.client.get(response.url)
        self.assertContains(review, f'href="{back}"', count=2)
        queued = self.client.post(response.url, self.new_people())
        self.assertEqual(self.client.get(queued.url).context["back_url"], back)
        unsafe = self.client.get(
            response.url.split("?")[0],
            {"return_intake": "next=https://invalid.example&type=text&page=2"},
        )
        self.assertEqual(
            unsafe.context["back_url"],
            reverse(
                "core:evidence:create",
                args=[self.case.pk],
                query={"type": "text", "page": 2},
                fragment="import-records-heading",
            ),
        )

    def test_processing_return_survives_cancel_confirmation_and_recovery(self):
        preview = self.prepare()
        review_query = {"reviews": "messages", "history_page": "2"}
        origin = reverse(
            "core:analysis:processing",
            args=(self.case.pk,),
            query={"reviews": "messages", "page": "2"},
            fragment="processing-history",
        )
        review_url = reverse(
            "phone:imessage_review", args=(self.case.pk, preview.pk), query=review_query
        )
        review = self.client.get(review_url)
        self.assertContains(review, f'href="{origin.replace("&", "&amp;")}"', count=2)
        confirmed = self.client.post(review_url, self.new_people())
        final = AnalysisRun.objects.get(parameters__phase="import")
        self.assertRedirects(
            confirmed,
            reverse(
                "phone:imessage_review",
                args=(self.case.pk, final.pk),
                query=review_query,
            ),
        )
        AnalysisRun.objects.filter(pk=final.pk).update(status="failed")
        stopped = self.client.get(confirmed.url)
        recovery = self.client.get(stopped.context["processing_details_url"])
        self.assertContains(recovery, f'href="{origin.replace("&", "&amp;")}"')

    def test_publication_verifies_changed_bytes_and_interpretation_after_confirmation(
        self,
    ):
        for drift in ("bytes", "interpretation"):
            with self.subTest(drift=drift):
                preview = self.prepare()
                if drift == "bytes":
                    document = DocumentEvidence.objects.get(
                        pk=preview.inputs[0]["evidence_id"]
                    )
                    with document.file.storage.open(document.file.name, "wb") as stream:
                        stream.write(message_csv({"Text": "Changed source bytes"}))
                else:
                    data = deepcopy(preview.result.data)
                    data["imessage"]["interpretation_sha256"] = "0" * 64
                    AnalysisResult.objects.filter(run=preview).update(data=data)
                with patch("phone.imessage_views.read_import_page") as read:
                    accepted = self.client.post(
                        self.review_url(preview), self.new_people()
                    )
                    read.assert_not_called()
                self.assertEqual(accepted.status_code, 302)
                final = AnalysisRun.objects.get(
                    parameters__phase="import", previous_run=preview
                )
                process_run(final.pk)
                final.refresh_from_db()
                self.assertEqual(final.status, "failed")
                self.assertFalse(TextMessageEvidence.objects.exists())
                self.assertFalse(CaseAnalysisBatch.objects.exists())
                response = self.client.get(accepted.url)
                self.assertContains(response, "The original remains retained.")
                AnalysisRun.objects.all().delete()
                DocumentEvidence.objects.all().delete()

    def test_archived_csv_cannot_start_confirm_or_publish_a_message_import(self):
        preview = self.prepare()
        document = DocumentEvidence.objects.get(pk=preview.inputs[0]["evidence_id"])
        processing = reverse("core:analysis:processing", args=[self.case.pk])
        pending = self.client.get(processing)
        self.assertContains(pending, "Review import")
        self.assertEqual(
            [run.pk for run in pending.context["message_reviews"]], [preview.pk]
        )
        self.client.post(self.url("archive", document, kind="document"))
        history = self.client.get(processing)
        self.assertFalse(history.context["message_reviews"])
        self.assertContains(history, "Prepare message review")
        review_url = self.review_url(preview)
        self.assertNotContains(self.client.get(review_url), ">Import messages</button>")
        self.assertContains(
            self.client.post(review_url, self.new_people()),
            "Restore this CSV before importing messages.",
            status_code=409,
        )
        self.assertNotContains(self.client.get(self.upload_url()), str(document.pk))
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )
        self.client.post(self.url("restore", document, kind="document"))
        self.assertEqual(
            self.client.post(review_url, self.new_people()).status_code, 302
        )
        final = AnalysisRun.objects.get(parameters__phase="import")
        self.client.post(self.url("archive", document, kind="document"))
        self.assertEqual(process_run(final.pk), "source_archived")
        final.refresh_from_db()
        self.assertEqual(final.status, "failed")
        self.assertEqual(final.error_code, "source_archived")
        self.assertFalse(TextMessageEvidence.objects.exists())
        self.assertFalse(AnalysisResult.objects.filter(run=final).exists())

    def test_progress_rechecks_case_access(self):
        preview = self.prepare()
        for role, status in (("viewer", 200), ("outsider", 404)):
            self.login(role)
            response = self.client.get(
                self.review_url(preview), HTTP_X_PANDECT_LIVE="1"
            )
            self.assertEqual(response.status_code, status)
        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(
            self.client.get(
                self.review_url(preview), HTTP_X_PANDECT_LIVE="1"
            ).status_code,
            404,
        )

    @override_settings(ACCOUNT_RATE_LIMITS={"imessage_row_review": "2/m/user"})
    def test_full_csv_reviews_and_confirmation_share_the_user_limit(self):
        preview = self.prepare()
        for _ in range(2):
            self.assertEqual(
                self.client.get(self.review_url(preview) + "?page=1").status_code,
                200,
            )
        with patch("phone.imessage_views.read_import_page") as read:
            self.assertEqual(
                self.client.get(self.review_url(preview) + "?page=1").status_code,
                429,
            )
            self.assertEqual(
                self.client.post(
                    self.review_url(preview), self.new_people()
                ).status_code,
                429,
            )
            # Routine navigation and automatic progress remain available.
            self.assertEqual(self.client.get(self.review_url(preview)).status_code, 200)
            self.assertEqual(
                self.client.get(
                    self.review_url(preview) + "?page=1", HTTP_X_PANDECT_LIVE="1"
                ).status_code,
                200,
            )
            read.assert_not_called()
        self.assertFalse(
            AnalysisRun.objects.filter(parameters__phase="import").exists()
        )

    @override_settings(ACCOUNT_RATE_LIMITS={"imessage_row_review": "2/m/key"})
    def test_full_csv_reviews_share_the_case_limit_across_members(self):
        preview = self.prepare()
        for role, status in (("owner", 200), ("editor", 200), ("viewer", 429)):
            self.login(role)
            response = self.client.get(self.review_url(preview) + "?page=1")
            self.assertEqual(response.status_code, status)
        self.login("outsider")
        self.assertEqual(
            self.client.get(self.review_url(preview) + "?page=1").status_code, 404
        )
