"""Retain source bytes and reported direction from the conversation upload."""

from datetime import UTC, datetime
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from audio.models import AudioEvidence
from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.analysis.tests.testing import wav_bytes
from core.models import CaseAnalysisBatch
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person
from phone.analysis.lead_candidates import select_message_lead_sources
from phone.conversations import conversation_url
from phone.grouping_sources import checked_message, matching_originals
from phone.models import TextMessageEvidence
from text.analysis.attributed_sources import writing_originals


class VoiceNoteIntakeTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.peer = Person.objects.create(case=cls.case, first_name="Case recipient")
        cls.foreign = Person.objects.create(case=cls.other_case, first_name="Foreign")
        cls.add_url = reverse(
            "phone:add_voice_note", args=(cls.case.pk, cls.person.pk, cls.peer.pk)
        )

    def voice_payload(self, **overrides):
        return {
            "file": SimpleUploadedFile("voice.wav", wav_bytes(), "audio/wav"),
            "sender": str(self.peer.pk),
            "submission_id": str(uuid4()),
            "occurred_at": "2026-12-01T15:16:17Z",
        } | overrides

    def test_editor_adds_exact_recording_and_retries_without_a_duplicate(self):
        self.login("editor")
        self.assertContains(self.client.get(self.add_url), "Add voice note")
        token = str(uuid4())
        payload = self.voice_payload(submission_id=token)
        url = f"{self.add_url}?list_page=2"
        response = self.client.post(url, payload)
        note = TextMessageEvidence.objects.get()
        audio = AudioEvidence.objects.get()
        self.assertRedirects(response, conversation_url(self.case, note, list_page=2))
        self.assertEqual(
            (note.sender_id, note.recipient_id), (self.peer.pk, self.person.pk)
        )
        self.assertEqual(
            note.occurred_at, datetime(2026, 12, 1, 15, 16, 17, tzinfo=UTC)
        )
        self.assertEqual(note.body, "")
        self.assertEqual(note.voice_note_id, audio.pk)
        self.assertEqual(audio.uploaded_by, self.users["editor"])
        self.assertEqual(audio.sha256, sha256(wav_bytes()).hexdigest())
        self.assertEqual(note.original_data()["audio_sha256"], audio.sha256)
        self.assertEqual(note.sha256, sha256(note.original_bytes()).hexdigest())
        self.assertEqual(CaseAnalysisBatch.objects.get().scope["kind"], "audio")

        retry = self.client.post(url, self.voice_payload(submission_id=token))
        self.assertEqual(retry.headers["Location"], response.headers["Location"])
        rejected = self.client.post(
            url, self.voice_payload(submission_id=token, sender=str(self.person.pk))
        )
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(TextMessageEvidence.objects.count(), 1)
        self.assertEqual(AudioEvidence.objects.count(), 1)
        self.assertEqual(CaseAnalysisBatch.objects.count(), 1)

        play = reverse("core:evidence:audio_play", args=(self.case.pk, audio.pk))
        self.login("viewer")
        self.assertEqual(self.client.get(play).getvalue(), wav_bytes())
        self.login("outsider")
        self.assertEqual(self.client.get(play).status_code, 404)

    def test_viewer_revoked_editor_and_forged_people_cannot_upload(self):
        self.login("viewer")
        self.assertEqual(
            self.client.post(self.add_url, self.voice_payload()).status_code, 403
        )
        self.login("editor")
        self.assertEqual(
            self.client.post(
                self.add_url, self.voice_payload(sender=self.foreign.pk)
            ).status_code,
            400,
        )
        foreign_pair = reverse(
            "phone:add_voice_note", args=(self.case.pk, self.person.pk, self.foreign.pk)
        )
        self.assertEqual(self.client.get(foreign_pair).status_code, 404)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(
            self.client.post(self.add_url, self.voice_payload()).status_code, 404
        )
        self.assertFalse(AudioEvidence.objects.exists())
        self.assertFalse(TextMessageEvidence.objects.exists())

    @override_settings(PANDECT_MAX_FILE_BYTES=16)
    def test_rejects_file_over_upload_limit(self):
        self.login("owner")
        response = self.client.post(self.add_url, self.voice_payload())
        self.assertContains(response, "configured upload limit", status_code=413)
        self.assertFalse(AudioEvidence.objects.exists())

    def test_later_failure_rolls_back_both_records_and_new_file(self):
        self.login("owner")
        with patch(
            "phone.voice_note_views.start_added_evidence_analysis",
            side_effect=AnalysisError("source_changed"),
        ):
            self.assertEqual(
                self.client.post(self.add_url, self.voice_payload()).status_code, 503
            )
        self.assertFalse(AudioEvidence.objects.exists())
        self.assertFalse(TextMessageEvidence.objects.exists())
        self.assertFalse(any(path.is_file() for path in self.media_root.rglob("*")))

    def test_undated_voice_note_retains_unsupported_audio_and_labels_archive(self):
        self.login("owner")
        original = b"synthetic audio in an unsupported format"
        response = self.client.post(
            self.add_url,
            self.voice_payload(
                occurred_at="",
                file=SimpleUploadedFile("voice.ogg", original, "audio/ogg"),
            ),
        )
        note = TextMessageEvidence.objects.get()
        audio = AudioEvidence.objects.get()
        self.assertIsNone(note.occurred_at)
        target = conversation_url(self.case, note)
        self.assertRedirects(response, target, fetch_redirect_response=False)
        reader = self.client.get(target)
        self.assertContains(reader, "Time not recorded")
        self.assertContains(reader, "Download the original to listen.")
        download = self.client.get(self.url("download", audio, kind="audio"))
        self.assertEqual(b"".join(download.streaming_content), original)

        self.assertEqual(
            self.client.post(self.url("archive", audio, kind="audio")).status_code, 302
        )
        reader = self.client.get(target)
        self.assertContains(reader, "The original recording is archived.")
        self.assertNotContains(reader, "<audio")

        self.assertEqual(
            self.client.post(
                self.url("archive", note, kind="text-message")
            ).status_code,
            302,
        )
        with (
            patch("phone.message_lead_jobs.wake_message_lead_scan") as lead_scan,
            patch("phone.daily_tasks.wake_case_daily_analysis") as daily_analysis,
        ):
            restored = self.client.post(self.url("restore", note, kind="text-message"))
        self.assertEqual(restored.status_code, 302)
        self.assertContains(
            self.client.get(target), "The original recording is archived."
        )
        lead_scan.assert_not_called()
        daily_analysis.assert_called_once_with(self.case.pk)

    def test_voice_note_can_be_grouped_without_becoming_writing_or_lead_context(self):
        self.login("owner")
        self.assertEqual(
            self.client.post(self.add_url, self.voice_payload()).status_code, 302
        )
        note = TextMessageEvidence.objects.get()
        original = matching_originals(TextMessageEvidence.objects.all()).get(pk=note.pk)
        self.assertEqual(checked_message(original, self.case).pk, note.pk)
        text = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Reply",
            body="The reply.",
            sender=self.person,
            recipient=self.peer,
            occurred_at=note.occurred_at,
        )
        self.assertEqual(list(writing_originals(self.case)), [text])
        choices, _ = select_message_lead_sources(self.case, text)
        self.assertEqual(choices, [{"kind": "text-message", "id": str(text.pk)}])
