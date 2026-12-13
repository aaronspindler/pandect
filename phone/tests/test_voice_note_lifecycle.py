from datetime import UTC, datetime
from hashlib import sha256

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from audio.models import AudioEvidence
from core.evidence.deletion import execute_deletion, plan_deletion, plan_deletions
from core.evidence.deletion_plan import CASE_CONFLICT
from core.evidence.queries import scoped_direct_messages, scoped_evidence
from core.tests.testing import EvidenceTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import (
    CommunicationContext,
    MessageImageAttachment,
    TextMessageEvidence,
)


class VoiceNoteLifecycleTests(EvidenceTestMixin, TestCase):
    def voice_note(self, audio):
        recipient = Person.objects.create(case=self.case, first_name="Recipient")
        return self.new_evidence(
            TextMessageEvidence,
            title="Voice note",
            body="",
            recipient=recipient,
            occurred_at=datetime(2026, 11, 9, 14, 27, tzinfo=UTC),
            voice_note=audio,
        )

    def test_original_binds_direction_and_time_to_recording_checksum(self):
        audio = self.create_evidence(AudioEvidence)
        message = self.voice_note(audio)
        message.save()
        self.assertEqual(
            message.original_data(),
            {
                "schema": "pandect.voice-note.v1",
                "sender_id": str(self.person.pk),
                "recipient_id": str(message.recipient_id),
                "occurred_at": "2026-11-09T14:27:00+00:00",
                "audio_id": str(audio.pk),
                "audio_sha256": audio.sha256,
            },
        )
        self.assertEqual(message.sha256, sha256(message.original_bytes()).hexdigest())
        with self.assertRaises(IntegrityError), transaction.atomic():
            TextMessageEvidence.objects.filter(pk=message.pk).update(body="Extra text")
        message.voice_note = self.create_evidence(AudioEvidence)
        with self.assertRaisesMessage(
            ValidationError, "Original evidence cannot be changed"
        ):
            message.save()

    def test_rejects_foreign_recordings_and_withholds_inconsistent_rows(self):
        foreign = self.create_evidence(AudioEvidence, case=self.other_case)
        with self.assertRaisesMessage(ValidationError, "recording from this case"):
            self.voice_note(foreign).save()

        message = self.voice_note(self.create_evidence(AudioEvidence))
        message.save()
        TextMessageEvidence.objects.filter(pk=message.pk).update(voice_note=foreign)
        self.assertFalse(scoped_evidence(self.case, "text-message").exists())
        self.assertFalse(scoped_direct_messages(self.case).exists())
        self.assertEqual(plan_deletion(foreign, "audio").blocker, CASE_CONFLICT)

    def test_deleting_either_record_requires_review_of_both_and_removes_the_file(self):
        self.owner.is_superuser = True
        self.owner.save(update_fields=["is_superuser"])
        for kind in ("text-message", "audio"):
            with self.subTest(kind=kind):
                audio = self.create_evidence(AudioEvidence)
                message = self.voice_note(audio)
                message.save()
                message_pk, audio_pk, file = message.pk, audio.pk, audio.file

                plan = plan_deletion(message if kind == "text-message" else audio, kind)
                self.assertFalse(plan.blocker)
                deleted = {(entry["action"], entry["id"]) for entry in plan.entries}
                self.assertTrue(
                    {
                        ("Delete record", str(message_pk)),
                        ("Delete record", str(audio_pk)),
                        ("Delete file", str(audio_pk)),
                    }.issubset(deleted)
                )
                with self.captureOnCommitCallbacks(execute=True):
                    execute_deletion(plan, self.owner)

                self.assertFalse(
                    TextMessageEvidence.objects.filter(pk=message_pk).exists()
                )
                self.assertFalse(AudioEvidence.objects.filter(pk=audio_pk).exists())
                self.assertFalse(file.storage.exists(file.name))

    def test_deleting_voice_note_keeps_audio_only_when_an_imported_link_survives(self):
        self.owner.is_superuser = True
        self.owner.save(update_fields=["is_superuser"])
        for remove_imported in (False, True):
            with self.subTest(remove_imported=remove_imported):
                audio = self.create_evidence(AudioEvidence)
                note = self.voice_note(audio)
                note.save()
                imported = self.create_evidence(
                    TextMessageEvidence, recipient=note.recipient
                )
                document = self.create_evidence(DocumentEvidence)
                context = CommunicationContext.objects.create(
                    case=self.case,
                    message=imported,
                    source_document=document,
                    source_sha256=document.sha256,
                    source_row=1,
                    source_start=0,
                    source_end=1,
                    raw_sender="Synthetic sender",
                    parser_version="imessage-html-v1",
                    timezone="UTC",
                )
                attachment = MessageImageAttachment.objects.create(
                    context=context,
                    audio=audio,
                    part=0,
                    kind="audio",
                    path="voice.caf",
                )
                file = audio.file
                selected = [note, imported] if remove_imported else [note]

                plan = plan_deletions(selected, "text-message")
                self.assertFalse(plan.blocker)
                deleted = {(entry["action"], entry["id"]) for entry in plan.entries}
                for action in ("Delete record", "Delete file"):
                    self.assertEqual(
                        (action, str(audio.pk)) in deleted, remove_imported
                    )

                with self.captureOnCommitCallbacks(execute=True):
                    execute_deletion(plan, self.owner)

                self.assertFalse(
                    TextMessageEvidence.objects.filter(pk=note.pk).exists()
                )
                self.assertEqual(
                    TextMessageEvidence.objects.filter(pk=imported.pk).exists(),
                    not remove_imported,
                )
                self.assertEqual(
                    MessageImageAttachment.objects.filter(pk=attachment.pk).exists(),
                    not remove_imported,
                )
                self.assertEqual(
                    AudioEvidence.objects.filter(pk=audio.pk).exists(),
                    not remove_imported,
                )
                self.assertEqual(file.storage.exists(file.name), not remove_imported)
