"""Synthetic message CSV interpretation, provenance, and publication regressions."""

import csv
import io
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4, uuid5

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from cases.models import Case, CaseMembership
from core.analysis.errors import AnalysisError
from core.analysis.result_validation import validate_output
from core.analysis.sources import Source
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult, AnalysisRun
from core.storage import retain_uploaded_originals
from core.task_delivery import TaskDelivery
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from image.models import ImageEvidence
from image.tests.testing import jpeg_bytes
from people.models import Person
from phone.analysis.deterministic.imessage import (
    HEADERS,
    MAX_FIELD_CHARS,
    MISSING_GROUP_SENDER,
    PARSER_VERSION,
    iter_import_rows,
    message_import_roles,
    prepare_import,
    read_import_page,
)
from phone.conversations import imported_contexts, matching_copy_groups
from phone.message_import_publication import apply_import, stage_import
from phone.models import CommunicationContext, TextMessageEvidence


def csv_content(*rows, headers=HEADERS, **overrides):
    """Build a synthetic export without private source material."""
    base = (
        dict.fromkeys(headers, "")
        | {
            "Chat Session": "Synthetic correspondent",
            "Message ID": "synthetic-message-1",
            "Message Date": "2026-07-29 21:23:10",
            "Service": "iMessage",
            "Type": "Incoming",
            "Sender ID": "15555550101",
            "Sender Name": "Synthetic correspondent",
            "Status": "Read",
            "Text": 'Original café, quoted "text".\r\nSecond line.  ',
        }
        | overrides
    )
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, headers)
    writer.writeheader()
    for row in rows or ({},):
        writer.writerow(base | row)
    return stream.getvalue().encode("utf-8")


class IMessageImportTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.correspondent = Person.objects.create(
            case=self.case, first_name="Correspondent"
        )

    def source(self, content=None):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic message CSV export",
            file=ContentFile(content or csv_content(), name="messages.csv"),
        )
        return Source(str(uuid4()), "document", document)

    def preview(self, source, **date_bounds):
        parameters = {"phase": "preview", "timezone": "America/Toronto"} | date_bounds
        data = prepare_import([source], parameters)
        run = self.import_run(source, parameters, status=data["outcome"])
        AnalysisResult.objects.create(case=self.case, run=run, data=data)
        return run

    def import_run(self, source, parameters, *, status="queued", actor="owner"):
        return AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users[actor],
            operation="imessage_import",
            method_version="2",
            parameters=parameters,
            inputs=[
                {
                    "id": source.id,
                    "kind": "document",
                    "evidence_id": str(source.item.pk),
                    "sha256": source.item.sha256,
                }
            ],
            status=status,
        )

    def parameters(self, preview, *, create=False):
        return {
            "phase": "import",
            "preview_run_id": str(preview.pk),
            "timezone": "America/Toronto",
            "people": {
                role: {
                    "id": str(uuid5(preview.pk, role) if create else person.pk),
                    "create": {"first_name": f"New {role}"} if create else None,
                }
                for role, person in (
                    ("account", self.person),
                    ("correspondent", self.correspondent),
                )
            },
        }

    def confirmed(self, source, *, create=False, actor="owner"):
        preview = self.preview(source)
        parameters = self.parameters(preview, create=create)
        run = self.import_run(source, parameters, actor=actor)
        return run, prepare_import([source], parameters)

    def publish(self, run, data, source):
        with retain_uploaded_originals() as originals:
            return apply_import(run, data, [source], originals=originals)

    def quoted_reply(self, quote, *parents, target="original", edited="", previous=""):
        rows = [
            {
                "Message ID": "original",
                "Text": body,
                "Edited Date": edited,
                "Previous text": previous,
            }
            for body in parents
        ]
        source = self.source(
            csv_content(
                *rows,
                {
                    "Message ID": "response",
                    "Type": "Outgoing",
                    "Text": "Check the announcement.",
                    "Replying to": target,
                    "Quoted text": quote,
                },
                headers=(*HEADERS, "Quoted text", "Previous text"),
            )
        )
        run, data = self.confirmed(source)
        self.publish(run, data, source)
        reply = source.item.communication_contexts.get(native_message_id="response")
        return reply, reverse("phone:reply_quote", args=[self.case.pk, reply.pk])

    def test_literal_reply_quote_shows_whole_parent_offsets_and_edit(self):
        quote = "the crossing is cancelled"
        body = f"🛟 We deny that {quote}."
        reply, url = self.quoted_reply(quote, body)
        parent = reply.source_document.communication_contexts.get(
            native_message_id="original"
        )
        self.assertEqual(reply.message.body, "Check the announcement.")
        self.assertEqual(parent.message.body, body)
        self.assertEqual(reply.source_context["raw_fields"]["Quoted text"], quote)
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            reader = self.client.get(
                self.url("detail", reply.message, kind="text-message"), {"info": 1}
            )
            self.assertContains(reader, url)
            compared = self.client.get(url)
            self.assertContains(compared, "Partial quotation")
            self.assertContains(compared, f"🛟 We deny that <mark>{quote}</mark>.")
            start = body.index(quote)
            self.assertContains(
                compared, f"Character offsets {start}–{start + len(quote)}"
            )
            self.assertContains(compared, reply.source_sha256)
            self.assertContains(compared, parent.message.sha256)
            self.assertContains(compared, reply.message.sha256)
            self.assertContains(compared, "Export row 2")
            self.assertContains(compared, "Export row 3")
        retained_id = reply.message_id
        reply, edited_url = self.quoted_reply(
            quote, "Still sailing.", edited="2026-07-29 21:44:12", previous=quote
        )
        self.assertEqual(reply.message_id, retained_id)
        self.assertTrue(reply.linked_existing)
        compared = self.client.get(edited_url)
        self.assertContains(compared, "Different wording")
        self.assertContains(compared, "Previous text")
        self.assertContains(compared, "Full match")
        self.assertContains(compared, "2026-07-29 21:44:12")
        self.assertContains(compared, "Still sailing.")
        self.assertNotContains(compared, body)
        self.assertNotContains(compared, str(parent.pk))
        self.assertNotContains(compared, "Partial quotation")

    def test_reference_only_within_selected_export_even_when_wording_matches(self):
        self.login("viewer")
        for quote, parents, label in (
            ("Sailing.", ("Sailing.",), "Full match"),
            (" SAILING.", ("Sailing.",), "Different wording"),
            ("Sailing.", (), "Parent unavailable"),
            ("Sailing.", ("Sailing.", "Second candidate"), "Multiple candidates"),
            ("Sailing.", ("Sailing.", ""), "Multiple candidates"),
            ("Sailing.", ("Sailing. Sailing.",), "Multiple matching passages"),
            ("<em>café</em>\r\n", ("💡 <em>café</em>\r\nNext",), "Partial quotation"),
        ):
            with self.subTest(label=label):
                reply, url = self.quoted_reply(quote, *parents)
                page = self.client.get(url)
                self.assertContains(page, label)
                self.assertNotContains(page, "Second candidate")
                self.assertNotContains(page, "<em>café</em>")
                if label == "Partial quotation":
                    self.assertContains(page, "&lt;em&gt;café&lt;/em&gt;\r\n")
                if "unavailable" in label or "Multiple" in label:
                    self.assertNotContains(page, "Full match")
        self.assertEqual(reply.message.body, "Check the announcement.")

    def test_reply_needs_a_reference_a_quote_and_an_active_export(
        self,
    ):
        self.login("viewer")
        for quote, target in (("The same.", ""), (" ", "original")):
            reply, url = self.quoted_reply(quote, "The same.", target=target)
            self.assertEqual(self.client.get(url).status_code, 404)
            reader = self.client.get(
                self.url("detail", reply.message, kind="text-message"),
                {"source_context": reply.pk},
            )
            self.assertNotContains(reader, "Compare reply excerpt")
        reply, url = self.quoted_reply("Reference", "Reference confirmed.")
        self.assertEqual(self.client.post(url).status_code, 405)
        with patch("phone.reply_quotes.MAX_BYTES", 1):
            limited = self.client.get(url)
            self.assertContains(limited, "16 MiB", status_code=422)
            self.assertNotContains(limited, "Reference confirmed.", status_code=422)
        with patch("phone.reply_quotes.monotonic", return_value=0):
            slow = self.client.get(url)
            self.assertEqual(slow.status_code, 429)
            self.assertNotIn("Reference confirmed.", slow.text)
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "document",
            reply.source_document_id,
            archived=True,
        )
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_archiving_after_reply_verification_withholds_the_page(self):
        from phone.reply_quotes import _compare

        reply, url = self.quoted_reply("Preview", "Preview before the change.")
        self.login("viewer")

        def archive(*args):
            comparison = _compare(*args)
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "document",
                reply.source_document_id,
                archived=True,
            )
            return comparison

        with patch("phone.reply_quotes._compare", side_effect=archive):
            response = self.client.get(url)
        self.assertContains(response, "Reopen comparison", status_code=409)
        self.assertNotIn("Preview before", response.text)
        self.assertNotIn("Check the announcement.", response.text)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_reply_limit_and_empty_quotes_skip_the_export_read(self):
        self.login("viewer")
        _, empty = self.quoted_reply(" ", "No quote")
        _, quoted = self.quoted_reply("Excerpt", "Excerpt")
        with self.settings(ACCOUNT_RATE_LIMITS={"imessage_row_review": "2/m/user"}):
            with patch("phone.reply_quotes.reply_rows") as read:
                self.assertEqual(self.client.get(empty).status_code, 404)
                read.assert_not_called()
            self.assertContains(self.client.get(quoted), "Full match")
            with patch("phone.reply_quotes.reply_rows") as read:
                self.assertEqual(self.client.get(quoted).status_code, 429)
                read.assert_not_called()

    def test_quote_rechecks_export_service_and_time_on_both_rows(self):
        reply, url = self.quoted_reply("Preview", "Preview confirmed.")
        parent = reply.source_document.communication_contexts.get(
            native_message_id="original"
        )
        self.login("viewer")
        for row in (reply, parent):
            rows = CommunicationContext.objects.filter(pk=row.pk)
            for key, value in (
                ("raw_timestamp", "altered date"),
                ("account_identifiers", {"service": "altered service"}),
            ):
                with self.subTest(row=row.source_row, field=key):
                    rows.update(**{key: value})
                    response = self.client.get(url)
                    self.assertNotIn("altered", response.text)
                    self.assertNotIn("Partial quotation", response.text)
                    self.assertEqual(response.status_code, 409 if row == reply else 200)
                    rows.update(**{key: getattr(row, key)})
        self.assertContains(self.client.get(url), "Partial quotation")

    def test_secondary_quote_link_follows_primary_export_availability(self):
        primary, _ = self.quoted_reply("Preview", "Preview one")
        secondary, url = self.quoted_reply("Preview", "Preview two")
        self.assertEqual(primary.message_id, secondary.message_id)
        self.login("viewer")
        detail = self.url("detail", secondary.message, kind="text-message")
        params = {"info": 1, "source_context": secondary.pk}
        self.assertContains(self.client.get(detail, params), url)
        self.assertContains(self.client.get(url), "Partial quotation")
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "document",
            primary.source_document_id,
            archived=True,
        )
        self.assertNotContains(self.client.get(detail, params), url)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_quoted_reply_rechecks_both_originals_and_case_each_time(self):
        reply, url = self.quoted_reply("Preview", "Sensitive parent")
        parent = reply.source_document.communication_contexts.get(
            native_message_id="original"
        )
        self.login("viewer")
        self.assertContains(self.client.get(url), "Sensitive parent")
        self.assertEqual(
            self.client.get(
                reverse("phone:reply_quote", args=[self.other_case.pk, reply.pk])
            ).status_code,
            404,
        )
        self.login("outsider")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse("phone:reply_quote", args=[self.other_case.pk, reply.pk])
            ).status_code,
            404,
        )
        self.login("viewer")
        for record in (parent.message, reply.message):
            old = record.body
            TextMessageEvidence.objects.filter(pk=record.pk).update(
                body="private tampering"
            )
            withheld = self.client.get(url)
            self.assertNotIn("private tampering", withheld.text)
            self.assertNotIn("Sensitive parent", withheld.text)
            self.assertNotIn("Full match", withheld.text)
            TextMessageEvidence.objects.filter(pk=record.pk).update(body=old)
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "text-message",
            parent.message_id,
            archived=True,
        )
        missing = self.client.get(url)
        self.assertContains(missing, "Parent unavailable")
        self.assertNotContains(missing, "Sensitive parent")
        self.assertNotContains(missing, str(parent.message_id))
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "text-message",
            parent.message_id,
            archived=False,
        )
        self.assertContains(self.client.get(url), "Sensitive parent")
        case_user = CaseMembership.objects.get(
            case=self.case, user=self.users["viewer"]
        )
        case_user.delete()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("editor")
        (self.media_root / reply.source_document.file.name).write_bytes(b"replaced")
        unavailable = self.client.get(url)
        self.assertEqual(unavailable.status_code, 409)
        self.assertNotIn("Sensitive parent", unavailable.text)
        self.assertNotIn("Check the announcement.", unavailable.text)
        self.assertNotIn("Preview", unavailable.text)

    def test_preview_retains_exact_decoded_text_spans_and_raw_context(self):
        content = b"\xef\xbb\xbf" + csv_content(
            **{
                "Delivered Date": "2026-07-29 21:24:00",
                "Edited Date": "reported edit",
                "Deleted Date": "reported deletion",
                "Reactions": "Loved by a source account",
                "Subject": "A subject",
                "Attachment": "../../private/image.jpg",
                "Attachment type": "image/jpeg",
                "Replying to": "prior-message",
            }
        )
        source = self.source(content)
        data = prepare_import(
            [source], {"phase": "preview", "timezone": "America/Toronto"}
        )
        self.assertEqual(data["items"], [])
        item = next(iter_import_rows(source, {"timezone": "America/Toronto"}))
        values = item["values"]
        decoded = content.decode("utf-8-sig")
        span = decoded[values["source_start"] : values["source_end"]]
        cells = next(csv.reader(io.StringIO(span, newline="")))
        self.assertEqual(cells[HEADERS.index("Text")], item["text"])
        self.assertEqual(
            item["text"], 'Original café, quoted "text".\r\nSecond line.  '
        )
        self.assertEqual(values["source_row"], 2)
        self.assertEqual(values["occurred_at"], "2026-07-30T01:23:10+00:00")
        self.assertEqual(values["parser_version"], PARSER_VERSION)
        self.assertEqual(values["native_thread_id"], "")
        self.assertEqual(values["reply_to_id"], "prior-message")
        raw = values["source_context"]["raw_fields"]
        self.assertEqual(raw["Reactions"], "Loved by a source account")
        self.assertNotIn("Text", raw)
        self.assertEqual(values["attachments"][0]["href"], "../../private/image.jpg")
        self.assertNotIn("import_message", values)
        self.assertFalse(TextMessageEvidence.objects.exists())
        self.assertFalse(CommunicationContext.objects.exists())
        with source.item.file.open("rb") as original:
            self.assertEqual(original.read(), content)

    def test_incoming_outgoing_publication_and_repeat_are_duplicate_safe(self):
        source = self.source(
            csv_content(
                {},
                {
                    "Type": "Outgoing",
                    "Sender ID": "",
                    "Sender Name": "",
                    "Text": "Reply",
                },
            )
        )
        run, data = self.confirmed(source)
        self.assertEqual(self.publish(run, data, source), 2)
        contexts = list(CommunicationContext.objects.order_by("source_row"))
        self.assertEqual(contexts[0].message.sender, self.correspondent)
        self.assertEqual(contexts[0].message.recipient, self.person)
        self.assertEqual(contexts[1].message.sender, self.person)
        self.assertEqual(contexts[1].message.recipient, self.correspondent)
        self.assertEqual(contexts[1].raw_sender, "Outgoing")
        self.assertEqual(data["import_publication_version"], 2)
        self.assertEqual(data["metrics"]["created_rows"], 2)
        self.assertTrue(all(context.import_run_id == run.pk for context in contexts))
        self.assertEqual(self.publish(run, data, source), 0)
        self.assertEqual(TextMessageEvidence.objects.count(), 2)
        self.assertEqual(CommunicationContext.objects.count(), 2)
        self.assertEqual(data["metrics"]["reused_rows"], 2)

    def test_ambiguous_or_different_cross_export_rows_stay_separate(self):
        first = self.source()
        run, data = self.confirmed(first)
        self.assertEqual(self.publish(run, data, first), 1)
        for rows in (
            ({}, {"Text": "Different text with the same ID"}),
            ({"Message Date": "2026-07-29"},),
            ({"Service": "SMS"},),
            ({"Message ID": ""},),
            ({"Type": "Outgoing"},),
        ):
            with (
                self.subTest(rows=rows),
                patch("phone.message_import_publication.BATCH_SIZE", 1),
            ):
                source = self.source(csv_content(*rows))
                run, data = self.confirmed(source)
                self.assertEqual(self.publish(run, data, source), len(rows))
                self.assertFalse(
                    source.item.communication_contexts.filter(
                        linked_existing=True
                    ).exists()
                )

    def test_overlap_requires_active_message_and_active_source(self):
        for kind in ("document", "text-message"):
            with self.subTest(kind=kind):
                first = self.source(csv_content(**{"Message ID": kind}))
                self.publish(*self.confirmed(first), first)
                message = first.item.communication_contexts.get().message
                set_evidence_archive(
                    self.users["owner"],
                    self.case.pk,
                    kind,
                    first.item.pk if kind == "document" else message.pk,
                    archived=True,
                )
                second = self.source(
                    csv_content(**{"Message ID": kind, "Status": "Delivered"})
                )
                self.assertEqual(self.publish(*self.confirmed(second), second), 1)
                retained = second.item.communication_contexts.get().message
                self.assertNotEqual(retained.pk, message.pk)
                self.assertFalse(retained.is_archived)

    def test_active_secondary_export_can_support_another_verified_overlap(self):
        first = self.source()
        self.publish(*self.confirmed(first), first)
        message = first.item.communication_contexts.get().message
        second = self.source(csv_content(Status="Delivered"))
        self.assertEqual(self.publish(*self.confirmed(second), second), 0)
        set_evidence_archive(
            self.users["owner"], self.case.pk, "document", first.item.pk, archived=True
        )

        third = self.source(csv_content(Status="Read"))
        self.assertEqual(self.publish(*self.confirmed(third), third), 0)
        self.assertEqual(third.item.communication_contexts.get().message_id, message.pk)

    def test_excluded_row_still_makes_native_id_ambiguous_in_either_import_order(self):
        for repeated_first in (True, False):
            native_id = f"shared-{repeated_first}"
            repeated = csv_content({}, {"Text": ""}, **{"Message ID": native_id})
            single = csv_content(**{"Message ID": native_id})
            for content in (repeated, single) if repeated_first else (single, repeated):
                source = self.source(content)
                self.assertEqual(self.publish(*self.confirmed(source), source), 1)
                context = source.item.communication_contexts.get()
                self.assertEqual(context.native_id_unique, content == single)
            contexts = imported_contexts(
                self.case, pair=(self.person, self.correspondent)
            )
            self.assertFalse(
                matching_copy_groups(contexts)
                .filter(native_message_id=native_id)
                .exists()
            )

    def test_unverified_historical_context_never_absorbs_a_new_export(self):
        first = self.source()
        self.publish(*self.confirmed(first), first)
        first.item.communication_contexts.update(native_id_unique=None)
        second = self.source(csv_content(Status="Delivered"))
        self.assertEqual(self.publish(*self.confirmed(second), second), 1)
        self.assertFalse(second.item.communication_contexts.get().linked_existing)

    def test_later_export_keeps_historical_transcript_copies_grouped(self):
        legacy_ids = set()
        for status in ("Read", "Delivered"):
            source = self.source(csv_content(Status=status))
            self.publish(*self.confirmed(source), source)
            source.item.communication_contexts.update(native_id_unique=None)
            legacy_ids.add(source.item.communication_contexts.get().message_id)
        self.login("owner")
        url = reverse(
            "phone:conversation_detail",
            args=[self.case.pk, *sorted((self.person.pk, self.correspondent.pk))],
        )
        before = self.client.get(url).context["page_obj"].object_list
        self.assertEqual(len(before), 1)
        representative = before[0].pk

        source = self.source(csv_content(Status="Sent"))
        self.assertEqual(self.publish(*self.confirmed(source), source), 1)
        new_message = source.item.communication_contexts.get().message_id
        after = self.client.get(url).context["page_obj"].object_list
        self.assertEqual(
            {row.pk: row.copy_count for row in after},
            {representative: 2, new_message: 1},
        )
        selected = self.client.get(url, {"message": new_message}).context[
            "selected_message"
        ]
        self.assertEqual(selected.timeline_id, new_message)
        copies = (
            self.client.get(url, {"copies": representative})
            .context["page_obj"]
            .object_list
        )
        group = next(row.copy_page for row in copies if row.pk == representative)
        self.assertEqual({context.message_id for context in group}, legacy_ids)

    def test_linked_source_row_is_reused_on_retry(self):
        first = self.source()
        run, data = self.confirmed(first)
        self.assertEqual(self.publish(run, data, first), 1)
        second = self.source(csv_content(Status="Delivered"))
        run, data = self.confirmed(second)
        self.assertEqual(self.publish(run, data, second), 0)
        self.assertEqual(data["metrics"]["linked_rows"], 1)
        self.assertEqual(self.publish(run, data, second), 0)
        self.assertEqual(data["metrics"]["linked_rows"], 0)
        self.assertEqual(data["metrics"]["reused_rows"], 1)
        self.assertEqual(TextMessageEvidence.objects.count(), 1)
        self.assertEqual(CommunicationContext.objects.count(), 2)

    def test_group_publication_keeps_sender_mappings_and_one_source_destination(self):
        content = csv_content(
            {"Text": "First group sender"},
            {
                "Sender ID": "15555550102",
                "Sender Name": "Another sender",
                "Text": "Second group sender",
            },
            {"Type": "Outgoing", "Sender ID": "", "Text": "Account reply"},
            {"Sender ID": "", "Text": "No sender"},
        )
        source = self.source(content)
        preview = self.preview(source)
        summary = preview.result.data["imessage"]
        self.assertTrue(summary["is_group"])
        first, second = summary["senders"]
        self.assertNotEqual(first["key"], second["key"])
        self.assertEqual(second["id"], "15555550102")
        self.assertEqual(second["names"], ["Another sender"])
        self.assertEqual(
            preview.result.data["metrics"],
            {"source_rows": 4, "ready_rows": 3, "unresolved_rows": 1},
        )
        people = {
            "account": {"id": str(self.person.pk), "create": None},
            first["key"]: {"id": str(self.correspondent.pk), "create": None},
            second["key"]: {
                "id": str(uuid5(preview.pk, second["key"])),
                "create": {"first_name": "Reviewed sender"},
            },
        }
        parameters = preview.parameters | {
            "phase": "import",
            "preview_run_id": str(preview.pk),
            "people": people,
        }
        foreign = Person.objects.create(case=self.other_case, first_name="Foreign")
        foreign_parameters = parameters | {
            "people": people | {first["key"]: {"id": str(foreign.pk), "create": None}}
        }
        with self.assertRaises(AnalysisError) as raised:
            prepare_import([source], foreign_parameters)
        self.assertEqual(raised.exception.code, "imessage_invalid_confirmation")

        run = self.import_run(source, parameters)
        data, spool, marker = stage_import([source], parameters)
        self.assertIsNotNone(spool)
        with spool, transaction.atomic():
            self.assertEqual(
                apply_import(
                    run, data, [source], publication=spool, source_marker=marker
                ),
                3,
            )
        contexts = list(
            CommunicationContext.objects.select_related("message").order_by(
                "source_row"
            )
        )
        self.assertEqual([context.source_row for context in contexts], [2, 3, 4])
        self.assertEqual(
            [str(context.message.sender_id) for context in contexts],
            [people[role]["id"] for role in (first["key"], second["key"], "account")],
        )
        for context in contexts:
            self.assertEqual(context.source_document_id, source.item.pk)
            self.assertEqual(context.message.group_source_id, source.item.pk)
            self.assertIsNone(context.message.recipient_id)
            self.assertEqual(context.import_run_id, run.pk)
        self.assertEqual(
            contexts[1].account_identifiers["sender_name"], "Another sender"
        )
        self.assertEqual(contexts[2].account_identifiers["sender_id"], "")
        self.assertEqual(self.publish(run, data, source), 0)
        self.assertEqual(data["metrics"]["reused_rows"], 3)
        self.assertEqual(TextMessageEvidence.objects.count(), 3)

        separate_source = self.source(content)
        separate_preview = self.preview(separate_source)
        separate_parameters = parameters | {
            "preview_run_id": str(separate_preview.pk),
            "people": {
                role: {"id": choice["id"], "create": None}
                for role, choice in people.items()
            },
        }
        separate_run = self.import_run(separate_source, separate_parameters)
        self.assertEqual(
            self.publish(
                separate_run,
                prepare_import([separate_source], separate_parameters),
                separate_source,
            ),
            3,
        )
        self.assertEqual(TextMessageEvidence.objects.count(), 6)
        self.assertEqual(
            TextMessageEvidence.objects.filter(group_source=source.item).count(), 3
        )
        self.assertEqual(
            TextMessageEvidence.objects.filter(
                group_source=separate_source.item
            ).count(),
            3,
        )

    def test_late_sender_classifies_group_before_date_range_and_review_paging(self):
        import phone.analysis.deterministic.imessage as message_import

        source = self.source(
            csv_content(
                {"Sender ID": " ", "Text": "Blank sender in range"},
                {"Text": "Ready sender in range"},
                {
                    "Sender ID": "15555550102",
                    "Message Date": "2026-07-30 21:00:00",
                    "Text": "Second sender outside range",
                },
            )
        )
        with patch.object(message_import, "REVIEW_STEP_BYTES", 1):
            preview = self.preview(source, end_date="2026-07-29")
        data = preview.result.data
        summary = data["imessage"]
        self.assertTrue(summary["is_group"])
        (sender,) = message_import_roles(summary)
        self.assertEqual(
            data["metrics"],
            {
                "source_rows": 3,
                "ready_rows": 1,
                "unresolved_rows": 1,
                "date_excluded_rows": 1,
            },
        )
        review_parameters = preview.parameters | {
            "_imessage_text_limit_bytes": summary["text_limit_bytes"],
            "_imessage_interpretation_sha256": summary["interpretation_sha256"],
        }
        for page, source_row in ((1, 2), (2, 4)):
            options = {"page": page, "per_page": 1, "excluded_only": True}
            checkpoint_rows = read_import_page(
                source, review_parameters, retained=data, **options
            )
            self.assertEqual(
                checkpoint_rows, read_import_page(source, review_parameters, **options)
            )
            rows, total, _ = checkpoint_rows
            self.assertEqual(total, 2)
            (row,) = rows
            self.assertEqual(row["values"]["source_row"], source_row)
            if page == 1:
                self.assertEqual(
                    row["values"]["unresolved_reason"], MISSING_GROUP_SENDER
                )

        parameters = preview.parameters | {
            "phase": "import",
            "preview_run_id": str(preview.pk),
            "people": {
                sender: {
                    "id": str(uuid5(preview.pk, sender)),
                    "create": {"first_name": "New sender"},
                }
            },
        }
        before = Person.objects.count()
        forged = deepcopy(parameters)
        forged["people"]["account"] = {
            "id": str(uuid5(preview.pk, "account")),
            "create": {"first_name": "Unused account"},
        }
        with self.assertRaises(AnalysisError) as raised:
            prepare_import([source], forged)
        self.assertEqual(raised.exception.code, "imessage_invalid_confirmation")
        run = self.import_run(source, parameters)
        self.assertEqual(
            self.publish(run, prepare_import([source], parameters), source), 1
        )
        self.assertEqual(Person.objects.count(), before + 1)
        message = TextMessageEvidence.objects.get()
        self.assertEqual(message.group_source_id, source.item.pk)
        self.assertEqual(message.body, "Ready sender in range")

    def test_group_rejects_reviews_over_the_participant_limit(self):
        source = self.source(csv_content({}, {"Sender ID": "15555550102"}))
        with (
            patch("phone.analysis.deterministic.imessage.MAX_GROUP_SENDERS", 1),
            self.assertRaises(AnalysisError) as raised,
        ):
            prepare_import([source], {"phase": "preview", "timezone": "UTC"})
        self.assertEqual(raised.exception.code, "imessage_sender_limit")

    def test_outgoing_only_unknown_source_labels_allow_reviewed_associations(self):
        source = self.source(
            csv_content(
                **{
                    "Chat Session": "",
                    "Type": "Outgoing",
                    "Sender ID": "",
                    "Sender Name": "",
                }
            )
        )
        run, data = self.confirmed(source)
        self.assertEqual(data["imessage"]["chat_session"], "")
        self.assertEqual(data["imessage"]["sender_id"], "")
        self.assertEqual(data["imessage"]["sender_names"], [])
        self.assertEqual(self.publish(run, data, source), 1)
        self.assertEqual(TextMessageEvidence.objects.get().sender, self.person)

    def test_invalid_rows_are_excluded_while_raw_content_remains_reviewable(self):
        source = self.source(
            csv_content(
                {},
                {"Message Date": "invalid date", "Text": "Still retained"},
                {"Message Date": "2026-11-01 01:30:00"},
                {"Message Date": "2026-03-08 02:30:00"},
                {"Text": "", "Attachment": "https://invalid.example.test/image"},
                {"Type": "System"},
            )
        )
        run, data = self.confirmed(source)
        self.assertEqual(
            data["metrics"], {"source_rows": 6, "ready_rows": 1, "unresolved_rows": 5}
        )
        self.assertEqual(data["outcome"], "partial")
        rows = list(iter_import_rows(source, run.parameters))
        self.assertEqual(rows[1]["text"], "Still retained")
        self.assertTrue(all("unresolved_reason" in item["values"] for item in rows[1:]))
        self.assertEqual(self.publish(run, data, source), 1)
        self.assertEqual(data["metrics"]["unresolved_rows"], 5)

    def test_unexpected_row_exception_detail_never_enters_results_or_downloads(self):
        source = self.source()
        with patch(
            "phone.analysis.deterministic.imessage.interpret_message_time",
            side_effect=ValueError("private /operator/path: parser internals"),
        ):
            rows = list(iter_import_rows(source, {"timezone": "America/Toronto"}))
        self.assertEqual(
            rows[0]["values"]["unresolved_reason"],
            "Message fields could not be interpreted; review the source row.",
        )
        self.assertNotIn("private /operator/path", json.dumps(rows))
        self.assertNotIn("import_message", rows[0]["values"])

    def test_structurally_unsupported_csv_has_safe_failures(self):
        content = csv_content()
        invalid = (
            (
                content.replace(b"Chat Session", b"Other column", 1),
                "imessage_invalid_format",
            ),
            (content + b"short,row\r\n", "imessage_invalid_format"),
            (content + b'"unfinished', "imessage_invalid_format"),
            (content.replace(b"Original", b"\x00Original"), "imessage_invalid_format"),
            (content + b"\xff", "imessage_invalid_format"),
            (
                csv_content({}, {"Chat Session": "Another session"}),
                "imessage_multiple_chats",
            ),
        )
        for raw, code in invalid:
            with self.subTest(code=code), self.assertRaises(AnalysisError) as raised:
                prepare_import(
                    [self.source(raw)], {"phase": "preview", "timezone": "UTC"}
                )
            self.assertEqual(raised.exception.code, code)

    def test_normal_file_limit_and_per_field_safeguard_remain(self):
        for content, file_limit in (
            (csv_content(Text="x" * 20000), 10000),
            (csv_content(Text="x" * (MAX_FIELD_CHARS + 1)), 1024 * 1024),
        ):
            source = self.source(content)
            with self.assertRaises(AnalysisError) as raised:
                with self.settings(PANDECT_MAX_FILE_BYTES=file_limit):
                    prepare_import([source], {"phase": "preview", "timezone": "UTC"})
            self.assertEqual(raised.exception.code, "imessage_import_limit")

    def test_csv_limit_rejects_large_metadata_before_open_and_bounds_actual_bytes(self):
        source = self.source(csv_content(Text="x" * 20000))
        with patch("phone.message_csv.MAX_FILE_BYTES", 10000):
            with patch.object(source.item.file, "open") as opened:
                with self.assertRaises(AnalysisError) as raised:
                    prepare_import([source], {"phase": "preview", "timezone": "UTC"})
                self.assertEqual(raised.exception.code, "imessage_import_limit")
                opened.assert_not_called()
            source.item.byte_size = 1
            with self.assertRaises(AnalysisError) as raised:
                prepare_import([source], {"phase": "preview", "timezone": "UTC"})
            self.assertEqual(raised.exception.code, "imessage_import_limit")

    def test_more_than_ten_thousand_rows_have_a_compact_validated_result(self):
        count = 10001
        source = self.source(
            csv_content(
                *({} for _ in range(count)),
                **{
                    "Type": "Outgoing",
                    "Text": "x",
                    "Message Date": "",
                    "Chat Session": "",
                    "Sender ID": "",
                    "Sender Name": "",
                },
            )
        )
        data = prepare_import([source], {"phase": "preview", "timezone": "UTC"})
        self.assertEqual(data["metrics"]["source_rows"], count)
        self.assertEqual(data["metrics"]["ready_rows"], count)
        self.assertEqual(data["items"], [])
        self.assertLess(len(json.dumps(data).encode()), 65536)
        validate_output(data, [source])

    def test_preparation_rejects_exports_and_selections_above_publication_limits(self):
        source = self.source(csv_content({}, {}, Text="synthetic"))
        for limit, code in (
            ("MAX_SOURCE_ROWS", "imessage_source_row_limit"),
            ("MAX_READY_ROWS", "imessage_publication_limit"),
            ("MAX_READY_TEXT_BYTES", "imessage_publication_limit"),
        ):
            with (
                self.subTest(limit=limit),
                patch(f"phone.analysis.deterministic.imessage.{limit}", 1),
                self.assertRaisesMessage(AnalysisError, code),
            ):
                prepare_import([source], {"phase": "preview", "timezone": "UTC"})

    def test_full_publication_exceeds_previous_row_and_file_caps(self):
        count = 501
        source = self.source(csv_content(*({} for _ in range(count)), Text="x" * 4200))
        self.assertGreater(source.item.byte_size, 2 * 1024 * 1024)
        run, data = self.confirmed(source)
        self.assertEqual(self.publish(run, data, source), count)
        self.assertEqual(
            CommunicationContext.objects.filter(import_run=run).count(), count
        )
        self.assertEqual(TextMessageEvidence.objects.count(), count)
        self.assertEqual(self.publish(run, data, source), 0)
        self.assertEqual(data["metrics"]["reused_rows"], count)

    def test_streamed_unicode_multiline_spans_are_decoded_character_offsets(self):
        bodies = ("📱 café\r\n" * 1500, "Second record é\r\nend")
        content = b"\xef\xbb\xbf" + csv_content(
            {"Text": bodies[0]}, {"Text": bodies[1]}, Subject="é" * 9000
        )
        source = self.source(content)
        rows = list(iter_import_rows(source, {"timezone": "UTC"}))
        decoded = content.decode("utf-8-sig")
        for item, body in zip(rows, bodies, strict=True):
            values = item["values"]
            span = decoded[values["source_start"] : values["source_end"]]
            cells = next(csv.reader(io.StringIO(span, newline="")))
            self.assertEqual(cells[HEADERS.index("Text")], body)
            self.assertEqual(item["text"], body)
        second_start = rows[1]["values"]["source_start"]
        self.assertNotEqual(len(decoded[:second_start].encode("utf-8")), second_start)

    def test_review_page_verifies_source_and_digest_before_returning_bounded_rows(self):
        source = self.source(csv_content(*({} for _ in range(55)), Text="x" * 500))
        parameters = {"phase": "preview", "timezone": "UTC"}
        data = prepare_import([source], parameters)
        parameters |= {
            "_imessage_text_limit_bytes": data["imessage"]["text_limit_bytes"],
            "_imessage_interpretation_sha256": data["imessage"][
                "interpretation_sha256"
            ],
        }
        rows, total, samples = read_import_page(source, parameters, page=2)
        self.assertEqual(total, 55)
        self.assertEqual(len(rows), 25)
        self.assertEqual(rows[0]["values"]["source_row"], 27)
        self.assertEqual(len(rows[0]["text"]), 500)
        self.assertEqual(len(samples), 3)
        self.assertTrue(all(len(sample["text"]) <= 240 for sample in samples))
        with self.assertRaises(AnalysisError):
            read_import_page(
                source,
                parameters | {"_imessage_interpretation_sha256": "0" * 64},
                page=1,
            )
        with source.item.file.storage.open(source.item.file.name, "wb") as original:
            original.write(csv_content(Text="Changed after review"))
        with self.assertRaises(AnalysisError) as raised:
            read_import_page(source, parameters, page=1)
        self.assertEqual(raised.exception.code, "imessage_source_changed")

    def test_retained_checkpoints_seek_to_the_verified_multiline_page(self):
        import phone.analysis.deterministic.imessage as message_import

        source = self.source(
            b"\xef\xbb\xbf"
            + csv_content(*({"Text": f"é {i}\r\nnext "} for i in range(55)))
        )
        parameters = {"phase": "preview", "timezone": "UTC"}
        with patch.object(message_import, "REVIEW_STEP_BYTES", 1):
            retained = prepare_import([source], parameters)
        summary = retained["imessage"]
        parameters |= {
            "_imessage_text_limit_bytes": summary["text_limit_bytes"],
            "_imessage_interpretation_sha256": summary["interpretation_sha256"],
        }
        expected = read_import_page(source, parameters, page=2)
        with patch.object(
            message_import, "_raw_rows", wraps=message_import._raw_rows
        ) as read:
            self.assertEqual(
                read_import_page(source, parameters, page=2, retained=retained),
                expected,
            )
            self.assertEqual(read.call_args.kwargs["checkpoint"][2], 26)

    def test_summary_contact_labels_are_bounded_and_raw_rows_remain_complete(self):
        names = [f"Name {number} " + "x" * 300 for number in range(7)]
        source = self.source(csv_content(*({"Sender Name": name} for name in names)))
        data = prepare_import([source], {"timezone": "UTC"})
        summary = data["imessage"]
        self.assertEqual(len(summary["sender_names"]), 5)
        self.assertTrue(summary["sender_names_omitted"])
        self.assertTrue(summary["sender_names_truncated"])
        self.assertTrue(all(len(name) <= 255 for name in summary["sender_names"]))
        first = next(iter_import_rows(source, {"timezone": "UTC"}))
        self.assertEqual(
            first["values"]["account_identifiers"]["sender_name"], names[0]
        )

    def test_timezone_is_explicit_and_blank_message_time_remains_unknown(self):
        source = self.source(csv_content(**{"Message Date": ""}))
        with self.assertRaises(AnalysisError) as raised:
            prepare_import([source], {"phase": "preview"})
        self.assertEqual(raised.exception.code, "imessage_invalid_confirmation")
        run, data = self.confirmed(source)
        self.assertIsNone(
            next(iter_import_rows(source, run.parameters))["values"]["occurred_at"]
        )
        self.assertEqual(self.publish(run, data, source), 1)
        self.assertIsNone(TextMessageEvidence.objects.get().occurred_at)

    def test_date_bounds_use_inclusive_export_days_and_exclude_unknown_times(self):
        source = self.source(
            csv_content(
                {"Message Date": "2026-07-30 00:00:00"},
                {"Message Date": "2026-07-29T03:59:59+00:00"},
                {"Message Date": "2026-07-29T04:00:00+00:00"},
                {"Message Date": "2026-07-29 23:59:59.999999"},
                {"Message Date": ""},
                {"Message Date": "invalid"},
            )
        )
        start = {"start_date": "2026-07-29"}
        end = {"end_date": "2026-07-29"}
        for bounds, ready in (
            (start, [2, 4, 5]),
            (end, [3, 4, 5]),
            (start | end, [4, 5]),
        ):
            with self.subTest(bounds=bounds):
                parameters = {"timezone": "America/Toronto"} | bounds
                result = prepare_import([source], parameters)
                rows, total, _ = read_import_page(
                    source,
                    parameters
                    | {
                        "_imessage_interpretation_sha256": result["imessage"][
                            "interpretation_sha256"
                        ],
                    },
                    page=1,
                )
                self.assertEqual(total, 6)
                self.assertEqual(
                    [
                        row["values"]["source_row"]
                        for row in rows
                        if not row["values"].get("unresolved_reason")
                    ],
                    ready,
                )
                self.assertEqual(
                    result["metrics"],
                    {
                        "source_rows": 6,
                        "ready_rows": len(ready),
                        "date_excluded_rows": 4 - len(ready),
                        "unresolved_rows": 2,
                    },
                )

    def test_configured_text_byte_limit_excludes_only_oversized_message(self):
        source = self.source(csv_content({"Text": "ééé"}, {"Text": "ok"}))
        with self.settings(PANDECT_MAX_TEXT_BYTES=5):
            run, data = self.confirmed(source)
            self.assertEqual(data["metrics"]["ready_rows"], 1)
            row = next(iter_import_rows(source, run.parameters))
            self.assertIn("byte limit", row["values"]["unresolved_reason"])
            self.assertEqual(self.publish(run, data, source), 1)
        self.assertEqual(TextMessageEvidence.objects.get().body, "ok")

    def test_text_limit_drift_cannot_change_reviewed_exclusions_at_publication(self):
        for preview_limit, import_limit in ((5, 50), (50, 5), (50, 60)):
            with self.subTest(preview_limit=preview_limit, import_limit=import_limit):
                source = self.source(csv_content(Text="A reviewed message."))
                with self.settings(PANDECT_MAX_TEXT_BYTES=preview_limit):
                    preview = self.preview(source)
                parameters = self.parameters(preview, create=True)
                run = self.import_run(source, parameters)
                before = Person.objects.count()
                with self.settings(PANDECT_MAX_TEXT_BYTES=import_limit):
                    data = prepare_import([source], parameters)
                    with self.assertRaises(AnalysisError) as raised:
                        self.publish(run, data, source)
                self.assertEqual(raised.exception.code, "imessage_invalid_confirmation")
                self.assertEqual(Person.objects.count(), before)
                self.assertFalse(TextMessageEvidence.objects.exists())
                self.assertFalse(CommunicationContext.objects.exists())

    def test_new_people_are_created_once_and_later_edits_are_preserved(self):
        source = self.source()
        run, data = self.confirmed(source, create=True)
        before = Person.objects.count()
        self.assertEqual(self.publish(run, data, source), 1)
        self.assertEqual(Person.objects.count(), before + 2)
        person_id = run.parameters["people"]["account"]["id"]
        Person.objects.filter(pk=person_id).update(first_name="Reviewed later")
        retry_data = prepare_import([source], run.parameters)
        self.assertEqual(self.publish(run, retry_data, source), 0)
        self.assertEqual(Person.objects.count(), before + 2)
        self.assertEqual(Person.objects.get(pk=person_id).first_name, "Reviewed later")

    def test_publication_failure_rolls_back_people_messages_and_context(self):
        source = self.source(csv_content({}, {"Text": "Fail publication"}))
        run, data = self.confirmed(source, create=True)
        before = Person.objects.count()
        with (
            patch.object(
                CommunicationContext.objects,
                "bulk_create",
                side_effect=RuntimeError("Synthetic publication failure"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.publish(run, data, source)
        self.assertEqual(Person.objects.count(), before)
        self.assertFalse(TextMessageEvidence.objects.exists())
        self.assertFalse(CommunicationContext.objects.exists())

    def test_worker_staging_reads_once_and_rechecks_file_before_publication(self):
        source = self.source(csv_content(Text="Verified bytes"))
        run, _ = self.confirmed(source, create=True)
        data, spool, marker = stage_import([source], run.parameters)
        self.assertIsNotNone(marker)
        with spool:
            with (
                patch(
                    "phone.analysis.deterministic.imessage._raw_rows",
                    side_effect=AssertionError("Publication must use staged rows"),
                ),
                transaction.atomic(),
            ):
                self.assertEqual(
                    apply_import(
                        run, data, [source], publication=spool, source_marker=marker
                    ),
                    1,
                )
            self.assertEqual(TextMessageEvidence.objects.get().body, "Verified bytes")
            with source.item.file.storage.open(source.item.file.name, "wb") as original:
                original.write(csv_content(Text="Changed bytes"))
            with transaction.atomic(), self.assertRaises(AnalysisError) as error:
                apply_import(
                    run, data, [source], publication=spool, source_marker=marker
                )
            self.assertEqual(error.exception.code, "imessage_source_changed")

    def test_temporary_storage_copies_use_checksum_verified_publication(self):
        content = csv_content(Text="Verified temporary copy")
        source = self.source(content)

        def temporary_copy(_mode):
            opened = TemporaryFile()
            opened.write(content)
            opened.seek(0)
            return opened

        with (
            patch.object(
                source.item.file.storage, "path", side_effect=NotImplementedError
            ),
            patch.object(source.item.file, "open", side_effect=temporary_copy),
        ):
            preview = self.preview(source)
            self.assertNotIn("review", preview.result.data["imessage"])
            run = self.import_run(source, self.parameters(preview))
            data, spool, marker = stage_import([source], run.parameters)
            self.assertIsNone(spool)
            self.assertIsNone(marker)
            self.assertEqual(self.publish(run, data, source), 1)

            content = csv_content(Text="Changed temporary copy")
            with self.assertRaises(AnalysisError) as raised:
                self.publish(run, data, source)
            self.assertEqual(raised.exception.code, "imessage_source_changed")
        self.assertEqual(
            TextMessageEvidence.objects.get().body, "Verified temporary copy"
        )

    def test_all_excluded_rows_do_not_create_people(self):
        source = self.source(csv_content(Text=""))
        run, data = self.confirmed(source, create=True)
        before = Person.objects.count()
        self.assertEqual(self.publish(run, data, source), 0)
        self.assertEqual(Person.objects.count(), before)

    def test_changed_mapping_rejects_without_replacing_originals(self):
        source = self.source()
        run, data = self.confirmed(source)
        self.publish(run, data, source)
        parameters = deepcopy(run.parameters)
        parameters["people"]["account"]["id"] = str(self.correspondent.pk)
        changed = self.import_run(source, parameters)
        changed_data = prepare_import([source], parameters)
        with self.assertRaises(AnalysisError) as raised:
            self.publish(changed, changed_data, source)
        self.assertEqual(raised.exception.code, "imessage_conflict")
        self.assertEqual(TextMessageEvidence.objects.count(), 1)
        self.assertEqual(TextMessageEvidence.objects.get().recipient, self.person)

    def test_legacy_context_reuse_preserves_original_provenance_and_membership(self):
        source = self.source()
        run, data = self.confirmed(source)
        self.publish(run, data, source)
        context = CommunicationContext.objects.get()
        # Method 1 contexts predate the additive membership field.
        CommunicationContext.objects.filter(pk=context.pk).update(import_run=None)
        repeated = self.import_run(source, run.parameters)
        repeated_data = prepare_import([source], repeated.parameters)
        self.assertEqual(self.publish(repeated, repeated_data, source), 0)
        context.refresh_from_db()
        self.assertIsNone(context.import_run_id)
        self.assertEqual(context.parser_version, PARSER_VERSION)
        self.assertEqual(repeated_data["metrics"]["reused_rows"], 1)

    def test_import_membership_rejects_crosscase_run_and_survives_run_deletion(self):
        source = self.source()
        run, data = self.confirmed(source)
        self.publish(run, data, source)
        context = CommunicationContext.objects.get()
        foreign = AnalysisRun.objects.create(
            case=self.other_case,
            requested_by=self.users["outsider"],
            operation="imessage_import",
            method_version="2",
            parameters={"phase": "import"},
        )
        context.import_run = foreign
        with self.assertRaises(ValidationError):
            context.clean()
        context.import_run = self.import_run(self.source(), {"phase": "import"})
        with self.assertRaises(ValidationError):
            context.clean()
        run.delete()
        context.refresh_from_db()
        self.assertIsNone(context.import_run_id)
        self.assertEqual(TextMessageEvidence.objects.count(), 1)

    def test_stale_preview_timezone_and_tampered_result_are_rejected(self):
        source = self.source()
        run, data = self.confirmed(source)
        tampered = deepcopy(data)
        tampered["imessage"]["interpretation_sha256"] = "0" * 64
        with self.assertRaises(AnalysisError):
            self.publish(run, tampered, source)
        changed_zone = run.parameters | {"timezone": "UTC"}
        changed_run = self.import_run(source, changed_zone)
        with self.assertRaises(AnalysisError) as raised:
            self.publish(changed_run, prepare_import([source], changed_zone), source)
        self.assertEqual(raised.exception.code, "imessage_invalid_confirmation")
        wrong_preview = run.parameters | {"preview_run_id": str(uuid4())}
        with self.assertRaises(AnalysisError):
            self.publish(self.import_run(source, wrong_preview), data, source)
        self.assertFalse(TextMessageEvidence.objects.exists())

    def test_invalid_or_crosscase_person_choices_and_creation_are_rejected(self):
        source = self.source()
        preview = self.preview(source)
        foreign = Person.objects.create(case=self.other_case, first_name="Foreign")
        parameters = self.parameters(preview)
        parameters["people"]["account"]["id"] = str(foreign.pk)
        with self.assertRaises(AnalysisError):
            prepare_import([source], parameters)
        for create in ({}, {"email": "not-an-email"}, {"notes": "unsupported field"}):
            parameters = self.parameters(preview, create=True)
            parameters["people"]["account"]["create"] = create
            with self.assertRaises(AnalysisError):
                prepare_import([source], parameters)

    def test_revocation_and_viewer_cannot_publish(self):
        source = self.source()
        run, data = self.confirmed(source, actor="editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        with self.assertRaises(Http404):
            self.publish(run, data, source)
        viewer = self.import_run(source, run.parameters, actor="viewer")
        with self.assertRaises(PermissionDenied):
            self.publish(viewer, data, source)
        self.assertFalse(TextMessageEvidence.objects.exists())

    def test_checksum_drift_rejects_without_publishing(self):
        source = self.source()
        run, data = self.confirmed(source)
        with source.item.file.storage.open(source.item.file.name, "wb") as original:
            original.write(csv_content(Text="Different retained bytes"))
        with self.assertRaises(AnalysisError) as raised:
            self.publish(run, data, source)
        self.assertEqual(raised.exception.code, "imessage_source_changed")
        self.assertFalse(TextMessageEvidence.objects.exists())

    def test_text_is_not_duplicated_in_result_metadata(self):
        source = self.source(csv_content(Text="A unique synthetic message."))
        run, data = self.confirmed(source)
        self.assertEqual(json.dumps(data).count("A unique synthetic message."), 0)
        self.publish(run, data, source)
        self.assertEqual(json.dumps(data).count("A unique synthetic message."), 0)

    def html_publication(self, source, *, stage_paths=()):
        from phone.message_import_files import (
            attachment_manifest_sha256,
            update_review_files,
        )

        preview = self.preview(source, source_format="html")
        for path in stage_paths:
            update_review_files(
                self.users["owner"],
                self.case.pk,
                preview.pk,
                path=path,
                upload=SimpleUploadedFile(path.split("/")[-1], jpeg_bytes()),
            )
        params = self.parameters(preview) | {
            "source_format": "html",
            "attachment_manifest_sha256": attachment_manifest_sha256(preview),
        }
        return self.import_run(source, params), prepare_import([source], params)

    def test_html_csv_matching_time_direction_and_replay_in_both_orders(self):
        from phone.tests.test_message_html_parser import message_html_fixture, part

        for html_first in (False, True):
            csv_rows, html_fragments = [], []
            scenarios = [
                ("Incoming", -2, True),
                ("Incoming", 0, True),
                ("Incoming", 2, True),
                ("Incoming", 3, False),
                ("Outgoing", 0, True),
                ("Outgoing", 1, False),
            ]
            for direction, difference, _ in scenarios:
                native_id = "a" + str(uuid4())[1:]
                csv_rows.append(
                    {
                        "Message ID": native_id,
                        "Type": direction,
                        "Text": "hello",
                        "Message Date": "2025-01-02 13:02:20",
                    }
                )
                html_fragments.append(
                    message_html_fixture(
                        part('<span class="bubble">hello</span>'),
                        native_id=native_id.upper(),
                        timestamp=f"Jan 02, 2025 1:02:{20 + difference:02} PM",
                        direction="received"
                        if direction == "Incoming"
                        else "sent iMessage",
                        sender="peer" if direction == "Incoming" else "Me",
                    )
                )
            html_source = self.source("".join(html_fragments).encode())
            csv_source = self.source(csv_content(*csv_rows))
            html = self.html_publication(html_source)
            csv_run = self.confirmed(csv_source)
            first, second = (html, html_source), (csv_run, csv_source)
            if not html_first:
                first, second = second, first
            self.assertEqual(self.publish(*first[0], first[1]), 6)
            self.assertEqual(self.publish(*second[0], second[1]), 2)
            self.assertEqual(self.publish(*second[0], second[1]), 0)
            for row, (_, _, expected) in zip(csv_rows, scenarios, strict=True):
                identifier = row["Message ID"]
                retained = CommunicationContext.objects.filter(
                    native_message_id__in=(identifier, identifier.upper())
                )
                self.assertCountEqual(
                    retained.values_list("native_message_id", flat=True),
                    (identifier, identifier.upper()),
                )
                self.assertEqual(
                    retained.order_by().values("message_id").distinct().count(),
                    1 if expected else 2,
                )

    def test_excluded_html_row_with_different_uuid_casing_prevents_linking(self):
        from phone.tests.test_message_html_parser import message_html_fixture, part

        native_id = "a" + str(uuid4())[1:]
        csv_source = self.source(
            csv_content(
                **{
                    "Message ID": native_id,
                    "Text": "same",
                    "Message Date": "2025-01-02 13:02:03",
                }
            )
        )
        self.publish(*self.confirmed(csv_source), csv_source)
        html_source = self.source(
            "".join(
                message_html_fixture(
                    part(f'<span class="bubble">{body}</span>'),
                    native_id=identifier,
                    direction="received",
                    sender="Peer",
                )
                for identifier, body in ((native_id, "same"), (native_id.upper(), ""))
            ).encode()
        )
        self.assertEqual(
            self.publish(*self.html_publication(html_source), html_source), 1
        )
        self.assertFalse(html_source.item.communication_contexts.get().native_id_unique)

    def test_html_photo_only_repeated_paths_and_missing_reports(self):
        from phone.models import MessageImageAttachment
        from phone.tests.test_message_html_parser import message_html_fixture, part

        photo = part(
            '<div class="attachment"><img src="attachments/a/photo.jpg"></div>'
        )
        other = part(
            '<div class="attachment"><img src="attachments/b/missing.jpg"></div>'
        )
        marker = part(
            '<span class="attachment_error">Attachment does not exist!</span>'
        )
        caption = part('<span class="bubble">caption</span>')
        source = self.source(
            "".join(
                message_html_fixture(body, native_id=uuid4())
                for body in (
                    photo + other,
                    caption + photo + marker,
                    other,
                    marker,
                    photo,
                )
            ).encode()
        )
        run, data = self.html_publication(source, stage_paths=["a/photo.jpg"])
        self.assertEqual(self.publish(run, data, source), 3)
        self.assertEqual(data["metrics"]["unavailable_attachments"], 4)
        self.assertEqual(data["metrics"]["unresolved_rows"], 2)
        self.assertEqual(data["imessage"]["missing_image_paths"], ["b/missing.jpg"])
        self.assertEqual(ImageEvidence.objects.count(), 1)
        self.assertEqual(MessageImageAttachment.objects.count(), 3)
        empty = TextMessageEvidence.objects.filter(body="")
        self.assertEqual(empty.count(), 2)
        empty.first().full_clean()
        self.assertEqual(len(set(empty.values_list("sha256", flat=True))), 2)
        # A fresh review of the retained source reuses prior image occurrences.
        rerun, result = self.html_publication(source)
        with patch(
            "phone.analysis.deterministic.message_images.verify_file_contents"
        ) as verify:
            self.assertEqual(self.publish(rerun, result, source), 0)
            verify.assert_not_called()
        self.assertEqual(MessageImageAttachment.objects.count(), 3)

    def test_html_rereview_adds_video_without_replacing_legacy_photo_context(self):
        from phone.message_import_files import (
            attachment_manifest_sha256,
            update_review_files,
        )
        from phone.models import MessageImageAttachment
        from phone.tests.test_message_html_parser import message_html_fixture, part

        source = self.source(
            message_html_fixture(
                part(
                    '<div class="attachment">'
                    '<video src="attachments/chat/clip.mp4"></video></div>'
                )
                + part(
                    '<div class="attachment">'
                    '<img src="attachments/chat/photo.jpg"></div>'
                )
            ).encode()
        )
        legacy = self.html_publication(source, stage_paths=["chat/photo.jpg"])
        self.assertEqual(self.publish(*legacy, source), 1)
        context = CommunicationContext.objects.get()
        photo = MessageImageAttachment.objects.get()
        preview = self.preview(source, source_format="html", html_media=True)
        self.assertEqual(
            preview.result.data["imessage"]["media_paths"], {"chat/clip.mp4": "video"}
        )
        video_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
        update_review_files(
            self.users["owner"],
            self.case.pk,
            preview.pk,
            path="chat/clip.mp4",
            upload=SimpleUploadedFile("clip.mp4", video_bytes),
        )
        parameters = self.parameters(preview) | {
            "source_format": "html",
            "html_media": True,
            "attachment_manifest_sha256": attachment_manifest_sha256(preview),
        }
        run = self.import_run(source, parameters)
        self.assertEqual(
            self.publish(run, prepare_import([source], parameters), source), 0
        )
        self.assertEqual(TextMessageEvidence.objects.count(), 1)
        self.assertEqual(CommunicationContext.objects.count(), 1)
        self.assertEqual(
            CommunicationContext.objects.get().source_context, context.source_context
        )
        self.assertEqual(
            CommunicationContext.objects.get().attachments, context.attachments
        )
        self.assertEqual(MessageImageAttachment.objects.get(kind="photo").pk, photo.pk)
        video = MessageImageAttachment.objects.get(kind="video")
        self.assertEqual(video.context_id, context.pk)
        self.assertEqual(video.document.original_filename, "clip.mp4")
        with video.document.file.open("rb") as original:
            self.assertEqual(original.read(), video_bytes)

    def test_html_can_enrich_csv_message_and_rollback_image_writes(self):
        from phone.models import MessageImageAttachment
        from phone.tests.test_message_html_parser import message_html_fixture, part

        native_id = str(uuid4())
        csv_source = self.source(
            csv_content(
                **{
                    "Message ID": native_id,
                    "Message Date": "2025-01-02 13:02:01",
                    "Text": "caption",
                }
            )
        )
        self.publish(*self.confirmed(csv_source), csv_source)
        html = message_html_fixture(
            part('<span class="bubble">caption</span>')
            + part('<div class="attachment"><img src="attachments/a/photo.jpg"></div>'),
            native_id=native_id,
            direction="received",
            sender="Peer",
        )
        source = self.source(html.encode())
        run, data = self.html_publication(source, stage_paths=["a/photo.jpg"])
        with (
            patch.object(
                MessageImageAttachment.objects,
                "bulk_create",
                side_effect=RuntimeError("Interrupted"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.publish(run, data, source)
        self.assertEqual(ImageEvidence.objects.count(), 0)
        self.assertFalse(source.item.communication_contexts.exists())
        self.assertEqual(self.publish(run, data, source), 0)
        self.assertEqual(TextMessageEvidence.objects.count(), 1)
        self.assertEqual(ImageEvidence.objects.count(), 1)
        self.assertEqual(data["metrics"]["linked_rows"], 1)
        occurrence = MessageImageAttachment.objects.get()
        self.assertEqual(occurrence.context.source_document, source.item)
        self.assertEqual(occurrence.context.message.source_contexts.count(), 2)

    def test_html_matching_does_not_chain_or_link_conflicting_service(self):
        from phone.tests.test_message_html_parser import message_html_fixture, part

        native_id = str(uuid4())
        text = part('<span class="bubble">same</span>')
        html_source = self.source(
            message_html_fixture(
                text,
                native_id=native_id,
                direction="received",
                sender="Peer",
                timestamp="Jan 02, 2025 1:02:02 PM",
            ).encode()
        )
        self.publish(*self.html_publication(html_source), html_source)
        # Both CSVs are individually within 2s of the first HTML. Their
        # source observations disagree by 4s and must stay separate.
        for second, created in ((0, 0), (4, 1)):
            source = self.source(
                csv_content(
                    **{
                        "Message ID": native_id,
                        "Text": "same",
                        "Message Date": f"2025-01-02 13:02:{second:02}",
                    }
                )
            )
            self.assertEqual(self.publish(*self.confirmed(source), source), created)
        other_id = str(uuid4())
        source = self.source(
            csv_content(
                **{
                    "Message ID": other_id,
                    "Type": "Outgoing",
                    "Text": "same",
                    "Service": "SMS",
                    "Message Date": "2025-01-02 13:02:03",
                }
            )
        )
        self.publish(*self.confirmed(source), source)
        html_source = self.source(
            message_html_fixture(text, native_id=other_id).encode()
        )
        self.assertEqual(
            self.publish(*self.html_publication(html_source), html_source), 1
        )

    def test_archived_image_keeps_only_its_existing_occurrences(self):
        from phone.models import MessageImageAttachment
        from phone.tests.test_message_html_parser import message_html_fixture, part

        photo = part(
            '<div class="attachment"><img src="attachments/a/photo.jpg"></div>'
        )
        source = self.source(
            "".join(
                message_html_fixture(
                    photo, native_id=uuid4(), timestamp=f"Jan {day:02}, 2025 1:02:03 PM"
                )
                for day in (2, 3)
            ).encode()
        )
        preview = self.preview(source, source_format="html", end_date="2025-01-02")
        from phone.message_import_files import (
            attachment_manifest_sha256,
            update_review_files,
        )

        update_review_files(
            self.users["owner"],
            self.case.pk,
            preview.pk,
            path="a/photo.jpg",
            upload=SimpleUploadedFile("photo.jpg", jpeg_bytes()),
        )
        params = self.parameters(preview) | {
            "source_format": "html",
            "end_date": "2025-01-02",
            "attachment_manifest_sha256": attachment_manifest_sha256(preview),
        }
        run = self.import_run(source, params)
        self.assertEqual(self.publish(run, prepare_import([source], params), source), 1)
        image = ImageEvidence.objects.get()
        set_evidence_archive(
            self.users["owner"], self.case.pk, "image", image.pk, archived=True
        )
        rerun, data = self.html_publication(source)
        self.assertEqual(self.publish(rerun, data, source), 0)
        self.assertEqual(data["metrics"]["omitted_image_only_rows"], 1)
        self.assertEqual(data["metrics"]["unavailable_attachments"], 2)
        self.assertEqual(self.publish(rerun, data, source), 0)
        # Even restoring the image later must not change the saved report.
        set_evidence_archive(
            self.users["owner"], self.case.pk, "image", image.pk, archived=False
        )
        rerun.status = data["outcome"]
        rerun.save(update_fields=["status"])
        AnalysisResult.objects.create(case=self.case, run=rerun, data=data)
        self.login("owner")
        review = reverse("phone:imessage_review", args=(self.case.pk, rerun.pk))
        excluded = self.client.get(review, {"rows": "excluded"})
        self.assertFalse(excluded.context["source_error"])
        self.assertEqual(
            [row["values"]["source_row"] for row in excluded.context["rows"]],
            [2],
        )
        unavailable = self.client.get(review, {"rows": "unavailable"})
        self.assertFalse(unavailable.context["source_error"])
        self.assertEqual(
            [part["source_row"] for part in unavailable.context["rows"]], [1, 2]
        )
        self.assertEqual(MessageImageAttachment.objects.count(), 1)
        existing = MessageImageAttachment.objects.get()
        existing.kind = "sticker"
        with self.assertRaises(ValidationError):
            existing.save()
        foreign = ImageEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["owner"],
            title="Foreign",
            file=SimpleUploadedFile("other.jpg", jpeg_bytes()),
        )
        with self.assertRaises(ValidationError):
            MessageImageAttachment.objects.create(
                context=existing.context,
                part=2,
                image=foreign,
                kind="photo",
                path="a/other.jpg",
            )
        self.assertEqual(MessageImageAttachment.objects.count(), 1)


class ConcurrentIMessageConfirmationTests(TransactionTestCase):
    def test_parallel_confirmations_queue_one_run_without_creating_people(self):
        from phone.imessage_imports import confirm_import

        owner = get_user_model().objects.create_user(
            username="concurrent-imessage-owner"
        )
        case = Case.objects.create(owner=owner, name="Synthetic concurrent import")
        with TemporaryDirectory() as directory, self.settings(MEDIA_ROOT=directory):
            document = DocumentEvidence.objects.create(
                case=case,
                uploaded_by=owner,
                title="Synthetic concurrent messages",
                file=ContentFile(csv_content(), name="synthetic.csv"),
            )
            source = Source(str(uuid4()), "document", document)
            parameters = {"phase": "preview", "timezone": "America/Toronto"}
            data = prepare_import([source], parameters)
            preview = AnalysisRun.objects.create(
                case=case,
                requested_by=owner,
                operation="imessage_import",
                method_version="2",
                parameters=parameters,
                inputs=[
                    {
                        "id": source.id,
                        "kind": "document",
                        "evidence_id": str(document.pk),
                        "sha256": document.sha256,
                    }
                ],
                status="complete",
            )
            AnalysisResult.objects.create(case=case, run=preview, data=data)
            people = {
                role: {
                    "id": str(uuid5(preview.pk, role)),
                    "create": {"first_name": f"Reviewed {role}"},
                }
                for role in ("account", "correspondent")
            }
            barrier = Barrier(2)

            def confirm(_):
                close_old_connections()
                try:
                    actor = get_user_model().objects.get(pk=owner.pk)
                    barrier.wait(timeout=10)
                    run, created = confirm_import(actor, case.pk, preview.pk, people)
                    return run.pk, created
                finally:
                    connection.close()

            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(confirm, range(2)))
            self.assertEqual(len({identifier for identifier, _ in results}), 1)
            self.assertEqual(sorted(created for _, created in results), [False, True])
            self.assertEqual(
                AnalysisRun.objects.filter(parameters__phase="import").count(), 1
            )
            self.assertEqual(TaskDelivery.objects.count(), 1)
            self.assertFalse(Person.objects.exists())
            self.assertFalse(TextMessageEvidence.objects.exists())
            self.assertFalse(CommunicationContext.objects.exists())
