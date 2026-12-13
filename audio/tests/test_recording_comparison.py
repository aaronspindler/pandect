"""Two explicitly selected recordings or transcript versions, entirely local."""

import io
import json
import math
import struct
import wave
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse

from audio.analysis.recordings import MAX_DIFFERENCES, compare_recordings
from audio.models import AudioEvidence
from audio.tests.testing import m4a_bytes
from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_publication import insert
from core.analysis.errors import AnalysisError
from core.analysis.services import start_run
from core.analysis.source_picker import source_choices
from core.analysis.source_resolution import SourceResolutionCache, resolve_inputs
from core.analysis.source_selection import snapshot_source_references
from core.analysis.sources import output, selection
from core.analysis.tests.testing import mock_worker_operation, wav_bytes
from core.analysis.worker import process_run
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from phone.models import CallEvidenceAttachment, FaceTimeEvidence, PhoneCallEvidence

OPERATION = "recording_comparison"


def tone(start, end, frequency=440):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        samples = [
            round(8192 * math.sin(2 * math.pi * frequency * frame / 8000))
            for frame in range(start * 8000, end * 8000)
        ]
        wav.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return stream.getvalue()


@override_settings(PANDECT_AIRGAP=True)
class RecordingComparisonTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.users["owner"]
        self.create_url = reverse("core:analysis:create", args=[self.case.pk])

    def audio(self, content=None, *, case=None):
        case = case or self.case
        item = AudioEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title="Voicemail",
            file=ContentFile(content or wav_bytes(4), name="intake.wav"),
        )
        return f"audio:{item.pk}", item

    def addition(self, kind, *, audio=True):
        model = PhoneCallEvidence if kind == "phone-call" else FaceTimeEvidence
        call = model.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Reported call",
            sender=self.person,
            recipient=self.person,
        )
        addition = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            **{kind.replace("-", "_"): call},
            transcript="Separately supplied wording",
            file=ContentFile(wav_bytes(4), name="renamed.wav") if audio else None,
        )
        return f"{kind}:{call.pk}:{addition.pk}", addition

    def transcript(
        self, token, passages, *, status="complete", operation="transcription"
    ):
        inputs = snapshot_source_references(self.case, [selection(token)])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation=operation,
            method_version="4",
            inputs=inputs,
            status=status,
        )
        source = inputs[0]["id"]
        items = [
            {
                "label": "Transcript segment candidate",
                "source_ids": [source],
                "text": text,
                "anchors": [
                    {"source_id": source, "start_seconds": start, "end_seconds": end}
                ],
                **(options[0] if options else {}),
            }
            for start, end, text, *options in passages
        ]
        result = AnalysisResult.objects.create(
            case=self.case, run=run, data=output("Synthetic transcript", items=items)
        )
        return f"{token}{':-' if token.startswith('audio:') else ''}:{result.pk}"

    def queue(self, *tokens):
        run, _ = start_run(
            self.users["editor"],
            self.case.pk,
            OPERATION,
            [selection(x) for x in tokens],
        )
        self.assertFalse(run.external_processing)
        return run

    def compare(self, *tokens):
        run = self.queue(*tokens)
        with patch("core.analysis.gateway.GatewayClient.request") as external:
            result = process_run(run.pk)
            external.assert_not_called()
        self.assertEqual(result, str(run.result.pk))
        return run.result.data

    def test_call_and_facetime_match_standalone_bytes_despite_distinct_manifests(self):
        standalone, item = self.audio()
        for kind in ("phone-call", "facetime"):
            with self.subTest(kind=kind):
                token, addition = self.addition(kind)
                self.assertNotEqual(addition.sha256, item.sha256)
                data = self.compare(standalone, token)
                self.assertTrue(data["metrics"]["Exact audio-byte match"])
                self.assertEqual(
                    set(data["items"][0]["values"].values()), {item.sha256}
                )
                self.assertEqual(Path(addition.file.path).read_bytes(), wav_bytes(4))
                self.assertEqual(Path(item.file.path).read_bytes(), wav_bytes(4))
                self.assertNotIn(addition.transcript, json.dumps(data))

    def test_excerpts_reencoding_overlaps_and_unrelated_audio_are_unresolved(self):
        original, _ = self.audio(tone(0, 2))
        for label, content in (
            ("excerpt", tone(0, 1)),
            ("AAC encoding", m4a_bytes(seconds=2)),
            ("overlap", tone(1, 4)),
            ("unrelated", tone(0, 2, frequency=770)),
        ):
            with self.subTest(label=label):
                other, _ = self.audio(content)
                result = self.compare(original, other)
                self.assertFalse(result["metrics"]["Exact audio-byte match"])
                self.assertIn("unresolved", result["items"][0]["text"])
                self.assertNotIn("start_seconds", json.dumps(result))

    def test_picker_and_viewer_reopen_both_spans_on_exact_call_and_prior_versions(self):
        call, addition = self.addition("phone-call")
        rows = [(0, 1, "Greeting"), (1, 3, "Arrive Thursday"), (3, 4, "Goodbye")]
        first = self.transcript(call, rows)
        second = self.transcript(call, [rows[2], rows[0], (1, 3, "Arrive Tuesday")])
        self.login("editor")
        page = self.client.get(self.create_url, {"operation": OPERATION})
        choices = dict(page.context["form"].fields["sources"].choices)
        self.assertEqual(set(choices), {call, first, second})
        self.assertNotEqual(choices[first], choices[second])
        submission = {
            "operation": OPERATION,
            "sources": [first, second],
            "submission_id": uuid4(),
        }
        response = self.client.post(self.create_url, submission)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.client.post(self.create_url, submission).url, response.url
        )
        run = AnalysisRun.objects.get(operation=OPERATION)
        self.transcript(call, [(0, 4, "New version")])
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        self.assertEqual(process_run(run.pk), "complete")
        data = run.result.data
        self.assertEqual(data["metrics"]["Aligned intervals"], 3)
        self.assertEqual(data["metrics"]["Wording differences"], 1)
        self.assertEqual(data["metrics"]["Audio-byte SHA-256"], addition.audio_sha256)
        self.assertEqual(len(data["items"]), 1)
        self.login("viewer")
        self.assertEqual(self.client.post(self.create_url, submission).status_code, 403)
        page = self.client.get(response.url, {"finding": 1})
        self.assertNotContains(page, "Separately supplied wording")
        self.assertNotContains(page, "New version")
        for source, expected, cue, word in zip(
            page.context["items"][0]["sources"],
            (first, second),
            (1, 2),
            ("Thursday", "Tuesday"),
            strict=True,
        ):
            result_id = selection(expected)["result_id"]
            self.assertContains(self.client.get(source["url"]), word)
            self.assertIn(f"audio_transcript={result_id}", source["original_url"])
            self.assertIn(f"audio_attachment={addition.pk}", source["original_url"])
            self.assertIn(f"audio_cue={cue}", source["original_url"])
            reader = self.client.get(source["original_url"])
            self.assertContains(reader, "#t=1,3")
            self.assertContains(reader, word)
            self.assertContains(reader, "Cited passage")
        download = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        saved = json.loads(self.client.get(download).content)
        self.assertEqual(saved["result"], data)
        self.assertEqual(saved["provenance"]["method_version"], run.method_version)
        self.assertEqual(saved["inputs"], run.inputs)
        cache = SourceResolutionCache(self.case, with_content=False)
        self.assertTrue(
            all(
                not source.segments
                for source in resolve_inputs(run, self.case, cache=cache)
            )
        )
        self.assertTrue(
            all(
                "data" in prior.get_deferred_fields()
                for prior in cache.prior_results.values()
            )
        )
        with self.assertNumQueries(0):
            resolve_inputs(run, self.case, cache=cache)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for url in (download, response.url, source["original_url"]):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_missing_timing_overlaps_gaps_and_different_boundaries_do_not_align(self):
        original, _ = self.audio()
        first = self.transcript(original, [(n, n + 1, "baseline") for n in range(4)])
        other = self.transcript(
            original,
            [
                (0, 1, "coarse", {"label": "Coarse transcript candidate"}),
                (1, 2, "one"),
                (1.5, 2, "ambiguous"),
                (2, 2.5, "different boundary"),
                (3, 4, "unknown", {"anchors": []}),
                (4, 5, "outside the recording"),
            ],
            status="partial",
        )
        result = self.compare(first, other)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["outcome"], "partial")
        self.assertIn("unaligned", result["summary"])
        self.assertIn("partial coverage", " ".join(result["warnings"]))
        self.assertEqual(result["metrics"]["Unaligned entries in second version"], 6)
        self.assertNotIn("start_seconds", json.dumps(result))

    def test_matching_boundaries_do_not_hide_a_shared_gap_or_create_differences(self):
        token, _ = self.audio()
        rows = [(0, 1, "Same"), (3, 4, "Also same")]
        result = self.compare(
            self.transcript(token, rows), self.transcript(token, rows)
        )
        self.assertEqual(result["items"], [])
        self.assertEqual(result["metrics"]["Aligned intervals"], 2)
        self.assertEqual(result["outcome"], "partial")
        self.assertIn("Wording outside them is unknown", result["warnings"][0])

    def test_selection_requires_two_distinct_recordings_or_versions_of_one_recording(
        self,
    ):
        first, _ = self.audio()
        second, _ = self.audio()
        call, _ = self.addition("facetime", audio=False)
        row = [(0, 1, "Candidate")]
        version = self.transcript(first, row)
        other = self.transcript(second, row)
        wrong = self.transcript(first, row, operation="audio_metadata")
        self.assertNotIn(call, dict(source_choices(self.case, OPERATION)))
        for invalid in (
            (first,),
            (first, second, call),
            (first, first),
            (version, version),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                self.queue(*invalid)
        for invalid in (
            (first, call),
            (first, version),
            (version, other),
            (version, wrong),
        ):
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesMessage(AnalysisError, "invalid_recording_pair"),
            ):
                self.queue(*invalid)
        foreign, _ = self.audio(case=self.other_case)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        with self.assertRaises(Http404):
            self.queue(first, foreign)
        with self.assertRaisesMessage(AnalysisError, "source_changed"):
            self.queue(version, other.replace(second, first))
        self.assertFalse(AnalysisRun.objects.filter(operation=OPERATION).exists())

    def test_missing_file_changed_bytes_and_revocation_prevent_publication(self):
        first, item = self.audio()
        second, _ = self.audio()
        run = self.queue(first, second)
        Path(item.file.path).write_bytes(wav_bytes(4, value=80))
        self.assertEqual(process_run(run.pk), "source_changed")
        Path(item.file.path).unlink()
        with self.assertRaisesMessage(AnalysisError, "source_unavailable"):
            self.queue(first, second)
        Path(item.file.path).write_bytes(wav_bytes(4))
        run = self.queue(first, second)

        def revoke(sources, parameters):
            data = compare_recordings(sources, parameters)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return data

        with mock_worker_operation(run, revoke):
            self.assertEqual(process_run(run.pk), "access_removed")
        self.assertFalse(
            AnalysisResult.objects.filter(run__operation=OPERATION).exists()
        )

    def test_stale_transcript_or_audio_hash_withholds_saved_result_and_download(self):
        first, _ = self.audio()
        version = self.transcript(first, [(0, 4, "Earlier wording")])
        later = self.transcript(first, [(0, 4, "Later wording")])
        mismatch = self.transcript(
            first, [(0, 4, "Bad", {"values": {"Audio-byte SHA-256": "0" * 64}})]
        )
        with self.assertRaisesMessage(AnalysisError, "source_changed"):
            self.queue(version, mismatch)
        run = self.queue(version, later)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        AnalysisRun.objects.filter(result__pk=selection(later)["result_id"]).update(
            status="failed"
        )
        self.login("owner")
        detail = self.client.get(
            reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        )
        self.assertContains(detail, "result is withheld")
        self.assertNotContains(detail, "Earlier wording")
        self.assertEqual(
            self.client.get(
                reverse("core:analysis:download", args=[self.case.pk, run.pk])
            ).status_code,
            404,
        )

    def test_moved_changed_and_removed_cues_withhold_all_saved_comparison_links(self):
        original, _ = self.audio()
        first = self.transcript(original, [(0, 4, "Thursday")])
        second = self.transcript(original, [(0, 4, "Tuesday")])
        run = self.queue(first, second)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        args = [self.case.pk, run.pk]
        detail = reverse("core:analysis:detail", args=args)
        download = reverse("core:analysis:download", args=args)
        mark = reverse("core:important:mark_finding", args=[*args, 0])
        important = reverse("core:important:list", args=[self.case.pk])
        self.login("owner")
        self.assertEqual(self.client.post(mark, {"action": "mark"}).status_code, 302)
        self.assertContains(self.client.get(important), "Wording differs")
        for token, change in (
            (first, "moved"),
            (second, "matching"),
            (first, "changed"),
            (second, "removed"),
            (first, "invalid"),
        ):
            with self.subTest(change=change):
                retained = AnalysisResult.objects.filter(
                    pk=selection(token)["result_id"]
                )
                saved = retained.get().data
                changed = deepcopy(saved)
                cue = changed["items"][0]
                if change == "moved":
                    cue["anchors"][0]["start_seconds"] = 0.25
                elif change == "removed":
                    changed["items"].clear()
                elif change == "invalid":
                    changed["items"][0] = None
                else:
                    cue["text"] = "Thursday" if change == "matching" else "Saturday"
                retained.update(data=changed)
                with self.assertRaisesMessage(AnalysisError, "source_changed"):
                    resolve_inputs(
                        run,
                        self.case,
                        cache=SourceResolutionCache(self.case, with_content=False),
                    )
                page = self.client.get(detail, {"finding": 1})
                self.assertContains(page, "result is withheld")
                self.assertNotContains(page, "Wording differs")
                self.assertEqual(self.client.get(download).status_code, 404)
                self.assertNotContains(self.client.get(important), "Wording differs")
                self.assertEqual(
                    self.client.post(mark, {"action": "mark"}).status_code, 404
                )
                retained.update(data=saved)

    def test_transcript_changes_block_work_and_retained_retries_before_publication(
        self,
    ):
        token, _ = self.audio()
        first = self.transcript(token, [(0, 4, "Earlier wording")])
        second = self.transcript(token, [(0, 4, "Later wording")])
        run = self.queue(first, second)
        retained = AnalysisResult.objects.filter(pk=selection(first)["result_id"])
        data = retained.get().data
        data["items"][0]["text"] = "Updated wording"
        retained.update(data=data)
        self.assertEqual(process_run(run.pk), "source_changed")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
        with self.assertRaisesMessage(AnalysisError, "source_changed"):
            start_run(
                self.owner,
                self.case.pk,
                OPERATION,
                [selection(first), selection(second)],
                previous_run=run,
            )

    def test_transfer_preserves_exact_transcript_inputs_and_cue_links(self):
        original, _ = self.addition("phone-call")
        first = self.transcript(original, [(0.5, 3.25, "Meet at the café")])
        second = self.transcript(original, [(0.5, 3.25, "Meet at the pier")])
        run = self.queue(first, second)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        graph, files = capture(self.case)
        self.case.delete()
        restored = insert(
            json.loads(json.dumps(graph)),
            self.users["outsider"],
            "Destination case",
            {entry["id"]: entry["key"] for entry in files},
        )
        saved = AnalysisRun.objects.get(case=restored, pk=run.pk)
        self.assertEqual(saved.inputs, run.inputs)
        self.login("outsider")
        page = self.client.get(
            reverse("core:analysis:detail", args=[restored.pk, saved.pk])
        )
        self.assertContains(page, "Meet at the café")
        self.assertContains(page, "Meet at the pier")
        for link, token in zip(
            page.context["items"][0]["sources"], (first, second), strict=True
        ):
            self.assertIn(selection(token)["result_id"], link["original_url"])
            self.assertContains(self.client.get(link["original_url"]), "#t=0.5,3.25")

    def test_long_comparison_reduces_review_and_bounds_retained_differences(self):
        token, _ = self.audio()
        rows = [(n / 250, (n + 1) / 250, "Same words") for n in range(1000)]
        first = self.transcript(token, rows)
        changes = {30, 400, 900}
        revised = self.transcript(
            token,
            [
                (start, end, "Different words" if n in changes else text)
                for n, (start, end, text) in enumerate(rows)
            ],
        )
        result = self.compare(first, revised)
        self.assertEqual(result["metrics"]["Aligned intervals"], len(rows))
        self.assertEqual(
            [
                item["anchors"][0]["extraction_ranges"][0]["finding_index"]
                for item in result["items"]
            ],
            sorted(changes),
        )
        all_different = self.transcript(
            token, [(start, end, "Changed") for start, end, _ in rows]
        )
        result = self.compare(first, all_different)
        self.assertEqual(len(result["items"]), MAX_DIFFERENCES)
        self.assertEqual(result["metrics"]["Wording differences"], len(rows))
        self.assertEqual(result["outcome"], "partial")
