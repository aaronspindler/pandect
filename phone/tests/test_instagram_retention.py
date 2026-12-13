"""Retained Instagram navigation, source integrity, and evidence lifecycle."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from django.core.files.base import ContentFile
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cases.transfer_graph import capture
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.retention import set_archive_attribution
from core.task_delivery import execute_delivery
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from phone.instagram_parser import PARSER_VERSION
from phone.models import (
    CommunicationContext,
    ConversationDeletion,
    InstagramReview,
    InstagramSource,
    InstagramThread,
    MessageImageAttachment,
    TextMessageEvidence,
)


class InstagramRetentionTests(EvidenceViewTestMixin, TestCase):
    def thread(self, title="Imported thread"):
        return InstagramThread.objects.create(
            case=self.case, title=title, thread_path="inbox/synthetic"
        )

    def page(self, thread, number, body, *, group=False, padding=0):
        filename = f"message_{number}.json"
        content = (
            b'{"padding":"'
            + b"a" * padding
            + b'","messages":[{"content" : "Source \\u00e9 <b>"}]}'
        )
        source = InstagramSource.objects.create(
            document=DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["editor"],
                title=filename,
                file=ContentFile(content, name=filename),
            ),
            thread=thread,
            page_number=number,
            path=filename,
        )
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title=f"Instagram message {number}",
            sender=self.person,
            recipient=None if group else self.person,
            group_source=source.document if group else None,
            body=body,
            occurred_at=datetime(2026, 11, 2, 15, tzinfo=UTC),
        )
        context = CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=source.document,
            source_sha256=source.document.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            parser_version=PARSER_VERSION,
            timezone="UTC",
            raw_sender="Reported name",
            source_context={"json_pointer": "/messages/0"},
        )
        return source, context

    def video(self, context):
        original = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Instagram video",
            file=ContentFile(b"synthetic video download bytes", name="example.mp4"),
        )
        MessageImageAttachment.objects.create(
            context=context,
            document=original,
            part=1,
            path="videos/example.mp4",
            kind="video",
        )
        return original

    def thread_url(self, thread):
        return reverse("phone:instagram_thread", args=(self.case.pk, thread.pk))

    def test_pair_counts_dates_reader_and_search_include_all_active_channels(self):
        thread = self.thread()
        _, context = self.page(thread, 1, "Mixed channel Instagram")
        message = context.message
        regular = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            sender=message.sender,
            recipient=message.recipient,
            title="Synthetic ordinary",
            body="Mixed channel ordinary",
            occurred_at=message.occurred_at - timedelta(days=1),
        )
        self.login("viewer")
        url = reverse("phone:conversation_list", args=(self.case.pk,))
        row = self.client.get(url).context["page_obj"][0]
        self.assertEqual(row["message_count"], 2)
        self.assertEqual(row["last_recorded_at"], message.occurred_at)
        reader = self.client.get(row["url"], {"q": "Mixed channel"})
        self.assertEqual(reader.context["page_obj"].paginator.count, 2)
        self.assertContains(reader, "Match 1 of 2")
        set_archive_attribution(message, self.users["editor"], True)
        message.save(
            update_fields=["is_archived", "archive_changed_at", "archive_changed_by"]
        )
        row = self.client.get(url).context["page_obj"][0]
        self.assertEqual(row["message_count"], 1)
        self.assertEqual(row["last_recorded_at"], regular.occurred_at)
        self.assertNotContains(self.client.get(row["url"]), "Mixed channel Instagram")

    def test_separate_thread_entries_exact_source_links_and_private_video(self):
        thread = self.thread()
        second, later = self.page(thread, 2, "Second exported message")
        first, earlier = self.page(
            thread, 1, "First exported message", padding=2 * 1024**2
        )
        separate = self.thread("Separate import of same participants")
        self.page(separate, 1, "Another collection")
        video = self.video(later)
        self.login("viewer")

        listing = self.client.get(
            reverse("phone:conversation_list", args=(self.case.pk,))
        )
        self.assertContains(listing, self.thread_url(thread))
        self.assertContains(listing, self.thread_url(separate))
        self.assertContains(listing, "Person pairs · All channels")
        self.assertEqual(listing.context["page_obj"][0]["message_count"], 3)

        transcript = self.client.get(self.thread_url(thread))
        self.assertEqual(
            [entry.pk for entry in transcript.context["page_obj"]],
            [earlier.pk, later.pk],
        )
        self.assertNotContains(transcript, "Another collection")
        source_url = reverse(
            "phone:instagram_source", args=(self.case.pk, thread.pk, first.pk, 1)
        )
        self.assertContains(transcript, source_url)
        source = self.client.get(source_url)
        self.assertContains(source, "/messages/0")
        self.assertContains(source, "Source \\u00e9 &lt;b&gt;")
        self.assertContains(source, first.document.sha256)
        self.assertEqual(second.page_number, 2)

        detail = self.client.get(self.url("detail", video, "document"))
        self.assertContains(detail, f"message={later.message_id}")
        download = self.client.get(self.url("download", video, "document"))
        self.assertEqual(
            b"".join(download.streaming_content), b"synthetic video download bytes"
        )
        self.login("outsider")
        self.assertEqual(self.client.get(source_url).status_code, 404)
        self.assertEqual(self.client.get(self.thread_url(thread)).status_code, 404)
        self.assertEqual(
            self.client.get(self.url("download", video, "document")).status_code, 404
        )

    def test_one_source_page_can_be_archived_and_deleted_without_affecting_its_sibling(
        self,
    ):
        thread = self.thread()
        first, removed = self.page(thread, 1, "Group message one", group=True)
        second, surviving = self.page(thread, 2, "Group message two", group=True)
        removed_video = self.video(removed)
        surviving_video = self.video(surviving)
        supplement = InstagramReview.objects.create(
            case=self.case,
            thread=thread,
            requested_by=self.users["editor"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        separate = InstagramReview.objects.create(
            case=self.case,
            thread=self.thread("Other thread"),
            requested_by=self.users["editor"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        owner = self.users["owner"]
        owner.is_superuser = True
        owner.save(update_fields=["is_superuser"])
        set_archive_attribution(first.document, owner, True)
        first.document.save(
            update_fields=["is_archived", "archive_changed_at", "archive_changed_by"]
        )
        self.login("viewer")
        self.assertContains(
            self.client.get(self.thread_url(thread)), "message_1.json</a> · Archived"
        )

        plan = plan_deletion(first.document, "document")
        self.assertFalse(plan.blocker)
        execute_deletion(plan, owner)
        self.assertFalse(CommunicationContext.objects.filter(pk=removed.pk).exists())
        self.assertFalse(DocumentEvidence.objects.filter(pk=removed_video.pk).exists())
        self.assertFalse(InstagramReview.objects.filter(pk=supplement.pk).exists())
        self.assertTrue(InstagramReview.objects.filter(pk=separate.pk).exists())
        self.assertTrue(DocumentEvidence.objects.filter(pk=surviving_video.pk).exists())
        self.assertTrue(InstagramSource.objects.filter(pk=second.pk).exists())
        transcript = self.client.get(self.thread_url(thread))
        self.assertContains(transcript, "Group message two")
        self.assertNotContains(transcript, "Group message one")

    def test_case_transfer_preserves_thread_pages_and_exact_source_pointers(self):
        thread = self.thread()
        first, context = self.page(
            thread, 1, "Other side of the conversation", group=True
        )
        second, _ = self.page(thread, 2, "Another page", group=True)
        video = self.video(context)
        graph, files = capture(self.case)
        bad = deepcopy(graph)
        bad["records"]["phone.communicationcontext"][0]["source_context"][
            "json_pointer"
        ] = "/messages/7"
        with self.assertRaisesMessage(GraphError, "Instagram message's exact source"):
            validate(bad)

        destination = {}
        for row in files:
            key = f"evidence/cases/{self.case.pk}/{row['model']}/{uuid4().hex}"
            path = self.media_root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((self.media_root / row["key"]).read_bytes())
            destination[row["id"]] = key
        self.case.delete()
        with transaction.atomic():
            self.case = insert(graph, self.users["owner"], "Restored case", destination)

        original = InstagramThread.objects.get(pk=thread.pk)
        self.assertEqual(
            list(original.sources.values_list("pk", flat=True)), [first.pk, second.pk]
        )
        restored = CommunicationContext.objects.get(pk=context.pk)
        self.assertEqual(restored.source_context, {"json_pointer": "/messages/0"})
        self.assertEqual(restored.source_sha256, first.document.sha256)
        self.assertEqual(restored.image_attachments.get().document_id, video.pk)

    def test_admin_deletion_inventory_selects_one_instagram_thread(self):
        thread = self.thread()
        first, anchor = self.page(thread, 1, "First page")
        second, later = self.page(thread, 2, "Second page")
        _, other = self.page(self.thread("Separate import"), 1, "Different collection")
        owner = self.users["owner"]
        owner.is_staff = owner.is_superuser = True
        owner.save(update_fields=["is_staff", "is_superuser"])
        self.login("owner")
        start = reverse(
            "admin:phone_textmessageevidence_delete_conversation",
            args=(anchor.message_id,),
        )

        response = self.client.post(start)
        self.assertEqual(response.status_code, 302)
        job = ConversationDeletion.objects.get()
        self.assertEqual(job.target_kind, "instagram")
        self.assertEqual(job.first_id, thread.pk)
        self.assertTrue(execute_delivery(job.delivery_id))
        job.refresh_from_db()
        self.assertEqual(job.status, ConversationDeletion.Status.REVIEW, job.notice)
        self.assertEqual(job.message_count, 2)

        response = self.client.post(
            response.url, {"confirm": "yes", "fingerprint": job.fingerprint}
        )
        self.assertEqual(response.status_code, 302)
        job.refresh_from_db()
        self.assertTrue(execute_delivery(job.delivery_id))
        job.refresh_from_db()
        self.assertEqual(job.status, ConversationDeletion.Status.DONE, job.notice)
        self.assertFalse(
            TextMessageEvidence.objects.filter(
                pk__in=(anchor.message_id, later.message_id)
            ).exists()
        )
        self.assertTrue(
            TextMessageEvidence.objects.filter(pk=other.message_id).exists()
        )
        self.assertEqual(thread.sources.filter(pk__in=(first.pk, second.pk)).count(), 2)
