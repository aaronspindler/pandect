"""Access, consent and idempotence for a blind recording comparison."""

import io
import wave
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from audio.models import AudioEvidence
from core.analysis.operations import TRANSCRIPTION_COMPARISON
from core.analysis.retries import failed_checks
from core.analysis.services import start_run
from core.analysis.tests.test_gateway import TRANSCRIPTION_CONFIG
from core.analysis.tests.testing import external_grant_kwargs, wav_bytes
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin


@override_settings(PANDECT_AI_GATEWAY=TRANSCRIPTION_CONFIG)
class TranscriptionComparisonViewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        audio = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic recording",
            file=ContentFile(wav_bytes(seconds=4), name="example.wav"),
        )
        self.parent, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "transcription",
            [{"kind": "audio", "id": str(audio.pk)}],
            parameters={"backend": "gateway"},
            **external_grant_kwargs(self.case, "transcription"),
        )
        self.parent.status = AnalysisRun.Status.PARTIAL
        self.parent.save(update_fields=["status"])
        self.source_id = self.parent.inputs[0]["id"]
        AnalysisResult.objects.create(
            case=self.case,
            run=self.parent,
            provenance={},
            data={
                "summary": "Transcription",
                "items": [
                    {
                        "label": label,
                        "text": text,
                        "source_ids": [self.source_id],
                        "anchors": [
                            {
                                "source_id": self.source_id,
                                "start_seconds": start,
                                "end_seconds": end,
                            }
                        ],
                    }
                    for label, text, start, end in (
                        (
                            "Transcript segment candidate",
                            "Secret candidate for the blind step",
                            0,
                            1,
                        ),
                        ("Interval without transcribed text", "", 1, 4),
                    )
                ],
            },
        )
        self.compare_url = reverse(
            "core:analysis:transcription_compare", args=[self.case.pk, self.parent.pk]
        )
        self.clip_url = reverse(
            "core:analysis:transcription_clip",
            args=[self.case.pk, self.parent.pk, self.source_id],
        )
        self.login("owner")

    def listen(self):
        response = self.client.get(
            self.compare_url, {"step": "listen", "source": self.source_id, "target": 1}
        )
        self.assertContains(response, "Listen and record a reference")
        self.assertNotContains(response, "Secret candidate")
        return {
            "review_token": response.context["review_token"],
            "review-0-kind": "speech",
            "review-0-reference": "A phrase I heard",
        }

    def test_explicit_consent_is_required_and_submission_is_idempotent(self):
        form = self.listen()
        self.assertContains(
            self.client.post(self.compare_url, form), "Confirm the audio transfer"
        )
        self.assertFalse(
            AnalysisRun.objects.filter(operation=TRANSCRIPTION_COMPARISON).exists()
        )
        form["confirm_audio"] = "1"
        first = self.client.post(self.compare_url, form)
        again = self.client.post(self.compare_url, form)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(first.url, again.url)
        run = AnalysisRun.objects.get(operation=TRANSCRIPTION_COMPARISON)
        self.assertEqual(run.previous_run, self.parent)
        self.assertEqual(run.inputs, self.parent.inputs)
        self.assertEqual(run.parameters["targets"][0]["reference"], "A phrase I heard")
        self.assertEqual(
            run.parameters["_execution"], self.parent.parameters["_execution"]
        )

    def test_review_token_cannot_be_forwarded_to_another_editor(self):
        form = self.listen() | {"confirm_audio": "1"}
        self.login("editor")
        self.assertEqual(self.client.post(self.compare_url, form).status_code, 404)
        self.assertFalse(
            AnalysisRun.objects.filter(operation=TRANSCRIPTION_COMPARISON).exists()
        )

    def test_compare_is_available_from_a_focused_transcription_finding(self):
        details = reverse("core:analysis:detail", args=[self.case.pk, self.parent.pk])
        response = self.client.get(details, {"finding": 2})
        self.assertTrue(response.context["focused_finding"])
        self.assertContains(response, self.compare_url)

    def test_revoked_approval_after_listening_blocks_submission(self):
        form = self.listen() | {"confirm_audio": "1"}
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        response = self.client.post(self.compare_url, form)
        self.assertContains(
            response, "An approved transcription destination is required"
        )
        self.assertFalse(
            AnalysisRun.objects.filter(operation=TRANSCRIPTION_COMPARISON).exists()
        )

    def test_viewer_can_hear_case_clip_but_cannot_start_comparison(self):
        self.login("viewer")
        self.assertEqual(self.client.get(self.compare_url).status_code, 403)
        clip = self.client.get(self.clip_url, {"start": "1", "end": "2"})
        self.assertEqual(clip.status_code, 200)
        self.assertIn("private", clip["Cache-Control"])
        self.assertIn("no-store", clip["Cache-Control"])
        with wave.open(io.BytesIO(clip.content)) as decoded:
            self.assertEqual(decoded.getnframes() / decoded.getframerate(), 1)

    def test_comparisons_require_fresh_review_instead_of_generic_retries(self):
        response = self.client.post(
            self.compare_url, self.listen() | {"confirm_audio": "1"}
        )
        self.assertEqual(response.status_code, 302)
        run = AnalysisRun.objects.get(operation=TRANSCRIPTION_COMPARISON)
        run.status = AnalysisRun.Status.FAILED
        run.save(update_fields=["status"])
        self.assertFalse(failed_checks(self.case).filter(pk=run.pk).exists())
        retry_url = reverse("core:analysis:retry", args=[self.case.pk, run.pk])
        self.assertContains(
            self.client.post(retry_url, follow=True), "review the audio transfer"
        )
        self.assertEqual(
            AnalysisRun.objects.filter(operation=TRANSCRIPTION_COMPARISON).count(), 1
        )

    def test_outsider_cannot_decode_case_recording(self):
        self.login("outsider")
        with patch("core.analysis.transcription_compare_views.review_clip") as decode:
            self.assertEqual(
                self.client.get(self.clip_url, {"start": "1", "end": "2"}).status_code,
                404,
            )
        decode.assert_not_called()
