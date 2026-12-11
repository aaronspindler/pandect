"""The full reader's preparation and original-time citation routes."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from audio.models import AudioEvidence
from cases.models import CaseMembership
from core.analysis.result_reader import _recording_passages
from core.analysis.source_selection import snapshot_source_references
from core.analysis.sources import Source, output, source_item
from core.analysis.tests.testing import wav_bytes
from core.analysis.worker import process_run
from core.models import AnalysisResult, AnalysisRun, CaseAnalysisBatch
from core.tests.testing import EvidenceViewTestMixin
from phone.models import CallEvidenceAttachment, PhoneCallEvidence


class AudioReviewRouteTests(EvidenceViewTestMixin, TestCase):
    def test_preparation_is_local_and_reuses_active_and_published_results(self):
        item = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic recording",
            file=SimpleUploadedFile("review.wav", wav_bytes(seconds=4, value=0)),
        )
        action = self.url("audio_timeline", item, kind="audio")
        runs = AnalysisRun.objects.filter(case=self.case, operation="audio_metadata")
        self.login("viewer")
        self.assertEqual(self.client.get(action).status_code, 405)
        self.assertEqual(self.client.post(action).status_code, 403)
        self.assertFalse(runs.exists())

        batch = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            scope={"type": "added", "kind": "audio", "id": str(item.pk)},
        )
        self.login("owner")
        self.assertEqual(self.client.post(action).status_code, 302)
        self.assertFalse(runs.exists())
        batch.delete()

        self.assertEqual(self.client.post(action).status_code, 302)
        run = runs.get()
        self.assertIs(run.parameters.get("timeline_only"), True)
        self.assertFalse(run.external_processing)
        self.assertEqual(run.inputs[0]["sha256"], item.sha256)

        self.login("editor")
        self.assertEqual(self.client.post(action).status_code, 302)
        self.assertEqual(runs.count(), 1)
        process_run(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, AnalysisRun.Status.COMPLETE)
        self.assertIn("timeline", run.result.data["items"][0])
        self.assertEqual(self.client.post(action).status_code, 302)
        self.assertEqual(runs.count(), 1)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.post(action).status_code, 404)

    def test_preparation_requires_the_exact_selected_call_addition(self):
        def call(title):
            return PhoneCallEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title=title,
                sender=self.person,
                recipient=self.person,
            )

        selected, other = call("Selected call"), call("Other call")
        attachment = CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=selected,
            uploaded_by=self.users["owner"],
            file=SimpleUploadedFile("call.wav", wav_bytes()),
        )
        pinned = uuid4()
        query = (
            f"?audio_attachment={attachment.pk}&audio_transcript={pinned}&audio_cue=2"
        )
        self.login("owner")
        self.assertEqual(
            self.client.post(
                self.url("audio_timeline", other, kind="phone-call") + query
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                self.url("audio_timeline", selected, kind="phone-call")
            ).status_code,
            404,
        )
        response = self.client.post(
            self.url("audio_timeline", selected, kind="phone-call") + query
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"audio_attachment={attachment.pk}", response.url)
        self.assertIn(f"audio_transcript={pinned}", response.url)
        self.assertIn("audio_cue=2", response.url)
        self.assertEqual(
            AnalysisRun.objects.get(operation="audio_metadata").inputs[0][
                "attachment_id"
            ],
            str(attachment.pk),
        )

    def test_citation_links_keep_disjoint_passages_and_transcript_version(self):
        attachment, transcript = uuid4(), uuid4()
        url = f"/recording/?audio_attachment={attachment}#attachment-{attachment}"
        passages = _recording_passages(
            url,
            [
                (8, {"start_seconds": 7.1, "end_seconds": 8}),
                (2, {"start_seconds": 2, "end_seconds": 2.5}),
                (8, {"start_seconds": 7.1, "end_seconds": 8}),
            ],
            transcript,
        )
        self.assertEqual(len(passages), 2)
        for passage, cue, interval in zip(
            passages, (2, 8), ("2,2.5", "7.1,8"), strict=True
        ):
            parts = urlsplit(passage["url"])
            self.assertEqual(parts.fragment, f"attachment-{attachment}")
            self.assertEqual(
                parse_qs(parts.query),
                {
                    "audio_attachment": [str(attachment)],
                    "audio_transcript": [str(transcript)],
                    "audio_cue": [str(cue)],
                    "audio_interval": [interval],
                },
            )

    def test_old_transcript_citation_keeps_its_version_on_return_from_important(self):
        item = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Cited recording",
            file=SimpleUploadedFile("citation.wav", wav_bytes(seconds=4)),
        )
        snapshots = snapshot_source_references(
            self.case, [{"kind": "audio", "id": str(item.pk)}]
        )
        source = Source(snapshots[0]["id"], "audio", item)

        def transcript(phrase):
            run = AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.users["owner"],
                operation="transcription",
                method_version="test",
                status=AnalysisRun.Status.COMPLETE,
                inputs=snapshots,
            )
            row = source_item(
                source,
                "Transcript segment candidate",
                text=phrase,
                anchors=[source.anchor(start_seconds=1, end_seconds=2.5)],
                values={"Audio-byte SHA-256": item.sha256},
            )
            return AnalysisResult.objects.create(
                case=self.case,
                run=run,
                data=output("Synthetic transcript", items=[row]),
            )

        cited = transcript("Earlier saved wording")
        transcript("Current saved wording")
        self.login("owner")
        finding = self.client.get(
            reverse("core:analysis:detail", args=[self.case.pk, cited.run_id]),
            {"finding": "1"},
        )
        self.assertContains(finding, f"audio_transcript={cited.pk}")
        self.assertContains(finding, "audio_cue=0")

        query = {
            "audio_transcript": str(cited.pk),
            "audio_cue": "0",
            "audio_interval": "1,2.5",
        }
        reader = self.client.get(self.url("detail", item, kind="audio"), query)
        self.assertContains(reader, "Earlier saved wording")
        self.assertNotContains(reader, "Current saved wording")
        self.assertContains(reader, "#t=1,2.5")
        returned = self.client.post(
            reader.context["important_action_url"],
            {
                "action": "mark",
                "reader_return": reader.context["important_reader_return"],
            },
        )
        self.assertEqual(returned.status_code, 302)
        self.assertEqual(
            parse_qs(urlsplit(returned.url).query),
            {key: [value] for key, value in query.items()},
        )


class TimelineConcurrencyTests(EvidenceViewTestMixin, TransactionTestCase):
    def test_simultaneous_preparation_reuses_one_run_across_editors(self):
        self.setUpTestData()
        item = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Concurrent timeline recording",
            file=SimpleUploadedFile("recording.wav", wav_bytes()),
        )
        action = self.url("audio_timeline", item, kind="audio")
        clients = [Client(), Client()]
        for client, role in zip(clients, ("owner", "editor"), strict=True):
            client.force_login(self.users[role])
        ready = Barrier(len(clients))

        def prepare(client):
            try:
                ready.wait(timeout=10)
                return client.post(action).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            self.assertEqual(list(pool.map(prepare, clients)), [302, 302])
        self.assertEqual(
            AnalysisRun.objects.filter(
                case=self.case, operation="audio_metadata"
            ).count(),
            1,
        )
