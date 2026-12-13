"""Imported image provenance in the transcript, gallery and deletion inventory."""

from datetime import UTC, datetime
from uuid import uuid4

from django.core.files.base import ContentFile
from django.test import TestCase

from audio.models import AudioEvidence
from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_validation import validate
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.retention import set_evidence_archive
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from image.models import ImageEvidence
from people.models import Person
from phone.conversations import message_url
from phone.models import (
    CommunicationContext,
    MessageImageAttachment,
    TextMessageEvidence,
)


class MessageImageLifecycleTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.users["owner"]
        self.owner.is_superuser = True
        self.owner.save(update_fields=["is_superuser"])
        self.recipient = Person.objects.create(case=self.case, first_name="Recipient")
        self.defaults = {"case": self.case, "uploaded_by": self.owner}
        self.document = self.document_source("conversation.html")

    def document_source(self, name):
        return DocumentEvidence.objects.create(
            **self.defaults,
            title=name,
            file=ContentFile(b"synthetic source", name=name),
        )

    def source_row(
        self, message, document, linked=False, attachments=(), raw_timestamp=""
    ):
        return CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=document,
            source_sha256=document.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            raw_sender="Sender",
            raw_timestamp=raw_timestamp,
            attachments=list(attachments),
            timezone="UTC",
            linked_existing=linked,
            parser_version="imessage-csv-v1" if linked else "imessage-html-v1",
        )

    def message(self, body, *, occurred_at=None):
        message = TextMessageEvidence(
            **self.defaults,
            sender=self.person,
            recipient=self.recipient,
            body=body,
            occurred_at=occurred_at,
            title="Synthetic message",
            image_source_anchor=None if body else uuid4(),
        )
        if body:
            message.save()
        else:
            # Mirror atomic import publication, which prepares the original and
            # bulk-inserts the message together with its image provenance.
            message._prepare_original()
            TextMessageEvidence.objects.bulk_create([message])
        return message

    def attach(self, source, part):
        name = f"photo-{part}.png"
        image = ImageEvidence.objects.create(
            **self.defaults, title=name, file=ContentFile(b"synthetic image", name=name)
        )
        return MessageImageAttachment.objects.create(
            context=source, image=image, part=part, kind="photo", path=f"one/{name}"
        ).image

    def test_gallery_links_back_to_case_message_and_archive_hides_the_thumbnail(self):
        message = self.message("Caption")
        image = self.attach(self.source_row(message, self.document), 0)
        transcript = message_url(self.case, message)
        reader = self.url("detail", image, kind="image")
        self.login("viewer")
        self.assertContains(self.client.get(transcript), reader)
        self.assertContains(self.client.get(reader), transcript)
        set_evidence_archive(self.owner, self.case.pk, "image", image.pk, archived=True)
        archived = self.client.get(transcript)
        self.assertNotContains(archived, reader)
        self.assertNotContains(archived, image.original_filename)
        self.assertContains(archived, "1 archived attachment")
        self.assertContains(archived, "?state=archived")
        self.assertContains(self.client.get(reader), transcript)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for url in [reader, transcript, self.url("download", image, kind="image")]:
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_removing_html_preserves_csv_backed_message(self):
        first_time = datetime(2025, 1, 2, 13, 2, 20, tzinfo=UTC)
        message = self.message("Caption", occurred_at=first_time)
        original_digest = message.sha256
        source = self.source_row(
            message, self.document, raw_timestamp="2025-01-02 13:02:20"
        )
        image = self.attach(source, 0)
        csv = self.document_source("conversation.csv")
        survivor = self.source_row(
            message, csv, linked=True, raw_timestamp="2025-01-02 13:02:22"
        )
        plan = plan_deletion(self.document, "document")
        self.assertFalse(plan.blocker)
        removed = {
            entry["id"] for entry in plan.entries if entry["action"] == "Delete record"
        }
        self.assertIn(str(image.pk), removed)
        self.assertNotIn(str(message.pk), removed)
        execute_deletion(plan, self.owner)
        survivor.refresh_from_db()
        message.refresh_from_db()
        self.assertEqual(survivor.primary_message_id, message.pk)
        self.assertEqual(
            (message.occurred_at, message.sha256), (first_time, original_digest)
        )
        self.assertFalse(ImageEvidence.objects.filter(pk=image.pk).exists())
        self.login("viewer")
        for url in [
            message_url(self.case, message),
            self.url("detail", message, kind="text-message"),
        ]:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, "Retained transcript time")
                self.assertContains(response, "Time in this export")
                self.assertContains(response, "13:02:22")

    def test_message_info_keeps_unavailable_html_parts_in_the_import_report(self):
        message = self.message("Retained caption")
        self.source_row(
            message,
            self.document,
            attachments=[{"name": "unavailable-synthetic.png", "path": ""}],
        )
        self.login("viewer")
        info = self.client.get(
            self.url("detail", message, kind="text-message"), {"info": "1"}
        )
        self.assertContains(info, "Imported source context")
        self.assertNotContains(info, "unavailable-synthetic.png")

    def test_deleting_last_photo_accounts_for_the_empty_body_message(self):
        message = self.message("")
        source = self.source_row(message, self.document)
        first = self.attach(source, 0)
        second = self.attach(source, 1)
        plan = plan_deletion(first, "image")
        self.assertFalse(plan.blocker)
        execute_deletion(plan, self.owner)
        self.assertTrue(TextMessageEvidence.objects.filter(pk=message.pk).exists())
        plan = plan_deletion(second, "image")
        self.assertFalse(plan.blocker)
        self.assertIn(str(message.pk), {entry["id"] for entry in plan.entries})
        execute_deletion(plan, self.owner)
        self.assertFalse(TextMessageEvidence.objects.filter(pk=message.pk).exists())
        self.assertTrue(DocumentEvidence.objects.filter(pk=self.document.pk).exists())

    def test_audio_and_video_keep_bidirectional_sources_and_deletion_inventory(self):
        message = self.message("")
        source = self.source_row(message, self.document)
        photo = self.attach(source, 0)
        audio = AudioEvidence.objects.create(
            **self.defaults,
            title="Voice note",
            file=ContentFile(b"synthetic voice note", name="voice.caf"),
        )
        video = self.document_source("clip.mp4")
        MessageImageAttachment.objects.create(
            context=source, audio=audio, part=1, kind="audio", path="one/voice.caf"
        )
        MessageImageAttachment.objects.create(
            context=source, document=video, part=2, kind="video", path="one/clip.mp4"
        )
        graph, _files = capture(self.case)
        parts = {
            row["kind"]: row for row in graph["records"]["phone.messageimageattachment"]
        }
        self.assertNotIn("audio_id", parts["photo"])
        self.assertEqual(parts["photo"]["image_id"], str(photo.pk))
        self.assertEqual(parts["audio"]["audio_id"], str(audio.pk))
        self.assertEqual(parts["video"]["document_id"], str(video.pk))
        validate(graph)

        transcript = message_url(self.case, message)
        self.login("viewer")
        for kind, item in (("audio", audio), ("document", video)):
            reader = self.url("detail", item, kind=kind)
            self.assertContains(self.client.get(transcript), reader)
            self.assertContains(self.client.get(reader), transcript)

        plan = plan_deletion(video, "document")
        self.assertFalse(plan.blocker)
        self.assertNotIn(str(message.pk), {entry["id"] for entry in plan.entries})
        execute_deletion(plan, self.owner)
        plan = plan_deletion(self.document, "document")
        self.assertFalse(plan.blocker)
        self.assertLessEqual(
            {str(message.pk), str(audio.pk), str(photo.pk)},
            {entry["id"] for entry in plan.entries},
        )
