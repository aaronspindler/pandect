"""Exact-version recording review with synthetic retained results."""

from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings

from audio.models import AudioEvidence
from audio.reader import MAX_MOMENTS, recording_review, recording_snapshot
from audio.templatetags.audio_reader import audio_reader
from cases.models import CaseMembership
from core.analysis.catalogue import project_result
from core.analysis.source_resolution import resolve_inputs
from core.analysis.sources import Source, output, source_item
from core.analysis.tests.testing import wav_bytes
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from phone.models import CallEvidenceAttachment, PhoneCallEvidence


class RecordingReaderTests(EvidenceViewTestMixin, TestCase):
    def recording(self):
        return AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic recording",
            file=SimpleUploadedFile("test.wav", wav_bytes(seconds=12)),
        )

    def addition(self, call):
        return CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=call,
            uploaded_by=self.users["owner"],
            file=SimpleUploadedFile("test.wav", wav_bytes(seconds=12)),
        )

    def run_for(self, operation, inputs, *, items=None, case=None, status="complete"):
        run = AnalysisRun.objects.create(
            case=case or self.case,
            requested_by=(case or self.case).owner,
            operation=operation,
            method_version="test",
            status=status,
            inputs=inputs,
        )
        if items is None:
            return run
        result = AnalysisResult.objects.create(
            case=run.case, run=run, data=output("Synthetic result", items=items)
        )
        project_result(result)
        return result

    def speech(self, source, start, end, text, *, label="Transcript segment candidate"):
        target = source.attachment or source.item
        return source_item(
            source,
            label,
            text=text,
            anchors=[source.anchor(start_seconds=start, end_seconds=end)],
            values={
                "Audio-byte SHA-256": (
                    target.audio_sha256 if source.attachment else target.sha256
                )
            },
        )

    def transcript(self, item, *, attachment=None, status="complete"):
        kind = "phone-call" if attachment else "audio"
        source = Source(str(uuid4()), kind, item, attachment)
        snapshot = recording_snapshot(item, kind, attachment) | {"id": source.id}
        rows = [
            self.speech(source, 9, 11, "The other end of the call."),
            self.speech(source, 2, 5, "I will send the signed documents."),
            self.speech(
                source,
                5,
                9,
                "",
                label="Interval without transcribed text",
            ),
        ]
        return self.run_for("transcription", [snapshot], items=rows, status=status)

    def review(self, item, *, attachment=None, params=None, **kwargs):
        return recording_review(
            item,
            "phone-call" if attachment else "audio",
            attachment,
            case=self.case,
            params=params or {},
            **({"duration": 12} | kwargs),
        )

    def test_version_pin_cues_and_attachment_identity(self):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic call",
            sender=self.person,
            recipient=self.person,
        )
        attachment = self.addition(call)
        sibling = self.addition(call)
        old = self.transcript(call, attachment=attachment, status="partial")
        current = self.transcript(call, attachment=attachment)
        self.transcript(call, attachment=sibling)

        latest = self.review(call, attachment=attachment)
        self.assertTrue(latest["transcript_versions"][0]["selected"])
        self.assertEqual(
            parse_qs(urlsplit(latest["transcript_versions"][0]["url"]).query)[
                "audio_transcript"
            ],
            [str(current.pk)],
        )
        self.assertEqual(len(latest["transcript_versions"]), 2)

        pinned = self.review(
            call,
            attachment=attachment,
            params={
                "audio_transcript": str(old.pk),
                "audio_cue": "1",
                "audio_interval": "2,5",
                "q": "read only",
            },
        )
        self.assertEqual([cue["index"] for cue in pinned["transcript_cues"]], [1, 2, 0])
        first = pinned["transcript_cues"][0]
        self.assertTrue(first["cited"])
        self.assertEqual(pinned["citation_interval"], {"start": 2, "end": 5})
        query = parse_qs(urlsplit(first["url"]).query)
        self.assertEqual(query["audio_attachment"], [str(attachment.pk)])
        self.assertEqual(query["audio_transcript"], [str(old.pk)])
        self.assertEqual(query["audio_cue"], ["1"])
        self.assertEqual(query["q"], ["read only"])
        self.assertIn("partial", pinned["transcript_message"])

        mismatch = self.review(
            call,
            attachment=attachment,
            params={
                "audio_transcript": str(old.pk),
                "audio_cue": "1",
                "audio_interval": "5,9",
            },
        )
        self.assertFalse(any(cue["cited"] for cue in mismatch["transcript_cues"]))
        self.assertEqual(mismatch["citation_interval"], {"start": 5, "end": 9})

        unavailable = self.review(
            call, attachment=sibling, params={"audio_transcript": str(old.pk)}
        )
        self.assertNotIn("transcript_cues", unavailable)
        self.assertIn("unavailable", unavailable["transcript_message"])

    def test_moments_use_only_published_exact_version_and_disjoint_citations(self):
        item = self.recording()
        old = self.transcript(item)
        selected = self.transcript(item)
        snapshot = recording_snapshot(item, "audio", None)

        def claims(transcript, text, *, weak=False, report_only=False):
            source = Source(str(uuid4()), "audio", item)
            ranges = [
                {
                    "start": 0,
                    "end": len(row["text"]),
                    "finding_index": index,
                    "original_anchors": row["anchors"],
                }
                for index, row in enumerate(transcript.data["items"])
                if row["text"]
            ]
            row = source_item(
                source,
                "Commitment",
                text=text,
                values={"status": "reported commitment"},
                anchors=[
                    source.anchor(
                        start=0,
                        end=45,
                        derived_result_id=str(transcript.pk),
                        extraction_ranges=ranges,
                    )
                ],
            )
            if report_only:
                row["report_only"] = True
            rows = [row]
            if weak:
                rows.append(row | {"text": "Weak suggestion", "report_only": True})
            self.run_for(
                "content_events",
                [snapshot | {"id": source.id, "result_id": str(transcript.pk)}],
                items=rows,
            )

        claims(old, "Older suggestion")
        self.assertIn("not been analyzed", self.review(item)["moments_message"])
        claims(selected, "Saved suggestion", weak=True)
        context = self.review(item)
        self.assertEqual(
            [moment["text"] for moment in context["moments"]], ["Saved suggestion"]
        )
        intervals = context["moments"][0]["intervals"]
        self.assertEqual([(r["start"], r["end"]) for r in intervals], [(2, 5), (9, 11)])
        self.assertEqual(
            parse_qs(urlsplit(intervals[0]["url"]).query)["audio_transcript"],
            [str(selected.pk)],
        )
        claims(selected, "Replacement report-only suggestion", report_only=True)
        self.assertEqual(self.review(item)["moments"], [])

    def test_other_recordings_in_the_same_run_do_not_fill_the_moments_list(self):
        recording, unrelated = self.recording(), self.recording()
        inputs = [
            recording_snapshot(item, "audio", None)
            | {"id": str(uuid4()), "result_id": str(self.transcript(item).pk)}
            for item in (unrelated, recording)
        ]
        run = self.run_for("content_events", inputs)
        other_source, selected_source = resolve_inputs(run, self.case)

        def suggestion(source, text):
            segment = next(
                part for part in source.segments if part["end"] > part["start"]
            )
            return source_item(
                source,
                "Commitment",
                text=text,
                values={"status": "reported commitment"},
                anchors=[source.anchor(start=segment["start"], end=segment["end"])],
            )

        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data=output(
                "Synthetic mixed result",
                items=[
                    suggestion(other_source, f"Unrelated suggestion {index}")
                    for index in range(MAX_MOMENTS + 1)
                ]
                + [suggestion(selected_source, "Recording suggestion")],
            ),
        )
        project_result(result)
        self.assertEqual(
            [moment["text"] for moment in self.review(recording)["moments"]],
            ["Recording suggestion"],
        )

    def test_timeline_must_match_bytes_and_duration(self):
        item = self.recording()
        snapshot = recording_snapshot(item, "audio", None)
        source = Source(str(uuid4()), "audio", item)
        timeline = {
            "version": 1,
            "duration_seconds": 12,
            "waveform": [0.1, 0, 0.5],
            "quiet": [{"start": 4, "end": 7}],
            "markers": [{"start": 9, "end": 10, "label": "Sharp rise in peak level"}],
        }
        good = source_item(
            source,
            "Decoded recording metadata",
            values={
                "Audio-byte SHA-256": item.sha256,
                "Decoded duration (seconds)": 12,
            },
        ) | {"timeline": timeline}
        self.run_for("audio_metadata", [snapshot | {"id": source.id}], items=[good])
        self.run_for(
            "audio_metadata",
            [snapshot | {"id": source.id}],
            items=[good | {"values": {"Audio-byte SHA-256": "0" * 64}}],
        )

        result = self.review(item)
        self.assertEqual(result["timeline"], timeline)
        self.assertEqual(
            [m["label"] for m in result["timeline_markers"]],
            ["Sustained near-silence", "Sharp rise in peak level"],
        )
        mismatch = self.review(item, duration=6, editor=True)
        self.assertNotIn("timeline", mismatch)
        self.assertNotIn("prepare_url", mismatch)
        self.assertIn("duration", mismatch["timeline_message"])

    @override_settings(PANDECT_ANALYSIS_MAX_BYTES=100)
    def test_analysis_byte_limit_leaves_call_playback_and_verified_transcript_available(
        self,
    ):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic call",
            sender=self.person,
            recipient=self.person,
        )
        attachment = self.addition(call)
        self.transcript(call, attachment=attachment)
        request = RequestFactory().get("/", {"audio_attachment": attachment.pk})
        request.user = self.users["viewer"]
        context = {"request": request, "case": self.case, "kind": "phone-call"}
        valid = audio_reader(context, call, attachment, review=True)

        self.assertNotIn("error", valid)
        self.assertIn("play_url", valid)
        self.assertTrue(valid["review"]["transcript_cues"])
        self.assertIn("audio_interval", valid["review"]["transcript_cues"][0]["url"])

        original = Path(attachment.file.path)
        content = original.read_bytes()
        original.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
        invalid = audio_reader(context, call, attachment, review=True)
        self.assertIn("checksum", invalid["error"])
        self.assertNotIn("play_url", invalid)
        self.assertNotIn("transcript_cues", invalid["review"])

    def test_foreign_saved_transcript_and_revocation_do_not_leak_content(self):
        item = self.recording()
        own = self.transcript(item)
        foreign = self.run_for(
            "transcription",
            own.run.inputs,
            items=own.data["items"],
            case=self.other_case,
        )
        context = self.review(item, params={"audio_transcript": str(foreign.pk)})
        self.assertNotIn("transcript_cues", context)
        self.assertIn("unavailable", context["transcript_message"])

        self.login("viewer")
        url = self.url("detail", item, kind="audio")
        self.assertContains(self.client.get(url), "I will send the signed documents.")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)
