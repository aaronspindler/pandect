"""Compare synthetic originals using the isolated parser and a mocked service."""

import base64
import hashlib
import io
import wave
from unittest.mock import Mock

from django.test import SimpleTestCase

from audio.analysis.comparison import (
    compare_transcription,
    review_clip,
    valid_interval,
    validate_targets,
)
from core.analysis.errors import AnalysisError
from core.analysis.tests.testing import file_source, wav_bytes
from core.parsers import run_parser


def _target(start, end, *, reference="red blue", kind="speech"):
    return {
        "start_seconds": start,
        "end_seconds": end,
        "kind": kind,
        "reference": reference,
    }


def _reply(start, end, text, *, words=None):
    segment = {"start": start, "end": end, "text": text}
    if words is not None:
        segment["words"] = words
    return {"text": text, "segments": [segment]}


class TranscriptionComparisonTests(SimpleTestCase):
    def test_comparison_keeps_the_same_target_across_rates_and_window_placements(self):
        source = file_source(wav_bytes(seconds=61, rate=16000), "audio")
        client = Mock()
        client.request.side_effect = [
            _reply(29.2, 29.4, "red"),
            _reply(0.2, 0.4, "green"),
            _reply(29.2, 29.4, "red"),
            _reply(0.2, 0.4, "blue"),
            _reply(
                14.1,
                15.6,
                "red blue",
                words=[
                    {"start": 14.2, "end": 14.4, "word": "red"},
                    {"start": 15.2, "end": 15.4, "word": "blue"},
                ],
            ),
        ]

        data = compare_transcription(
            [source], {"targets": [_target(29, 31)]}, client=client
        )

        self.assertEqual(data["outcome"], "complete")
        self.assertEqual(data["items"], [])
        self.assertEqual(data["comparison"]["audio_sha256"], source.item.sha256)
        (target,) = data["comparison"]["targets"]
        base, grid, centered = target["variants"]
        self.assertEqual(
            [variant["rate"] for variant in target["variants"]], [8000, 16000, 16000]
        )
        self.assertEqual(base["score"]["substitutions"], 1)
        self.assertEqual(grid["score"]["recovered_words"], 1)
        self.assertEqual(centered["score"]["recovered_words"], 1)
        self.assertEqual(centered["score"]["substitutions"], 0)
        self.assertEqual(
            [candidate["timing"] for candidate in centered["candidates"]],
            ["word", "word"],
        )
        self.assertEqual(centered["candidates"][1]["start_seconds"], 30.2)
        self.assertEqual(centered["candidates"][1]["agrees_with"], ["grid_16k"])
        self.assertEqual(
            [
                [window["start_seconds"] for window in variant["windows"]]
                for variant in target["variants"]
            ],
            [[0, 30], [0, 30], [15]],
        )
        self.assertEqual(centered["windows"][0]["source_start_frame"], 240000)
        windows = [
            window for variant in target["variants"] for window in variant["windows"]
        ]
        for call, window in zip(client.request.call_args_list, windows, strict=True):
            operation, payload = call.args
            self.assertEqual(operation, "transcription")
            self.assertEqual(
                set(payload),
                {
                    "audio",
                    "task",
                    "language",
                    "vad_filter",
                    "condition_on_previous_text",
                },
            )
            sent = base64.b64decode(payload["audio"])
            self.assertEqual(hashlib.sha256(sent).hexdigest(), window["sha256"])
            with wave.open(io.BytesIO(sent), "rb") as wav:
                self.assertEqual(
                    wav.getnframes(), window["last_frame"] - window["first_frame"]
                )

    def test_segment_crossing_target_stays_visible_and_unscored(self):
        source = file_source(wav_bytes(seconds=10), "audio")
        client = Mock()
        client.request.return_value = _reply(7.5, 8.5, "unplaced text")

        data = compare_transcription(
            [source], {"targets": [_target(8, 9)]}, client=client
        )

        self.assertEqual(data["outcome"], "partial")
        (target,) = data["comparison"]["targets"]
        for variant in target["variants"]:
            self.assertEqual(variant["status"], "unclear_timing")
            self.assertIsNone(variant["score"])
            (candidate,) = variant["candidates"]
            self.assertEqual(candidate["timing"], "boundary")
            self.assertEqual(candidate["text"], "unplaced text")
        self.assertEqual(client.request.call_count, 2)

    def test_one_unavailable_variant_preserves_other_variant_scores(self):
        source = file_source(wav_bytes(seconds=61), "audio")
        client = Mock()
        client.request.side_effect = [
            AnalysisError("gateway_unavailable"),
            _reply(19.2, 19.8, "red"),
            _reply(14.7, 15.3, "red"),
        ]
        result = compare_transcription(
            [source], {"targets": [_target(19, 20, reference="red")]}, client=client
        )
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(result["metrics"]["Unavailable inference windows"], 1)
        base, grid, centered = result["comparison"]["targets"][0]["variants"]
        self.assertEqual(base["status"], "unavailable")
        self.assertEqual(base["windows"][0]["error_code"], "gateway_unavailable")
        self.assertIsNone(base["score"])
        for variant in (grid, centered):
            self.assertEqual(variant["score"]["deletions"], 0)
            self.assertNotIn("recovered_words", variant["score"])

    def test_revocation_stops_before_another_variant(self):
        source = file_source(wav_bytes(seconds=4), "audio")
        client = Mock()
        client.request.side_effect = AnalysisError("external_processing_not_approved")
        with self.assertRaisesMessage(
            AnalysisError, "external_processing_not_approved"
        ):
            compare_transcription([source], {"targets": [_target(1, 2)]}, client=client)
        client.request.assert_called_once()

    def test_quiet_control_insertions_and_unclear_speech_are_counted_separately(self):
        source = file_source(wav_bytes(seconds=10), "audio")
        client = Mock()
        client.request.return_value = _reply(0.2, 0.5, "invented")

        data = compare_transcription(
            [source],
            {
                "targets": [
                    _target(0, 1, reference="", kind="no_speech"),
                    _target(2, 3, reference="", kind="unclear"),
                ]
            },
            client=client,
        )

        control, unclear = data["comparison"]["targets"]
        for reviewed, unscored, total in zip(
            control["variants"],
            unclear["variants"],
            data["comparison"]["totals"],
            strict=True,
        ):
            self.assertEqual(reviewed["score"]["insertions"], 1)
            self.assertIsNone(unscored["score"])
            self.assertEqual(total["reviewed_no_speech_insertions"], 1)
            self.assertEqual(total["scored_targets"], 1)
        self.assertEqual(client.request.call_count, 2)

    def test_review_rejects_overlapping_ranges_and_unreviewed_words(self):
        for targets in (
            [_target(0, 2), _target(1, 3)],
            [_target(0, 1, kind="unclear")],
            [_target(0, 1, reference=".")],
        ):
            with (
                self.subTest(targets=targets),
                self.assertRaisesMessage(AnalysisError, "invalid_audio_comparison"),
            ):
                validate_targets(targets)

    def test_local_playback_is_a_bounded_copy_of_the_requested_interval(self):
        source = file_source(wav_bytes(seconds=3), "audio")
        clip = review_clip(source, 0.75, 1.5)
        with wave.open(io.BytesIO(clip), "rb") as wav:
            self.assertEqual(wav.getframerate(), 16000)
            self.assertEqual(wav.getnframes(), 12000)
            self.assertEqual(wav.getnchannels(), 1)

    def test_decimal_ranges_at_the_target_and_context_limits_are_accepted(self):
        target = _target(510.07, 540.07)
        self.assertEqual(validate_targets([target]), [target])
        self.assertTrue(valid_interval(510.07, 546.07, 600, 36))
        self.assertFalse(valid_interval(510.07, 546.071, 600, 36))

    def test_comparison_profiles_are_applied_inside_the_isolated_aac_parser(self):
        from audio.tests.testing import m4a_bytes

        audio = m4a_bytes(seconds=1, channels=2, rate=48000)
        for rate in (8000, 16000):
            with self.subTest(rate=rate):
                metadata, pcm = run_parser(
                    "audio_transcription", audio, options={"comparison_rate": rate}
                )
                self.assertEqual(metadata["sample_rate"], rate)
                self.assertEqual(metadata["channels"], 1)
                self.assertEqual(metadata["source_sample_rate"], 48000)
                self.assertEqual(metadata["source_channels"], 2)
                self.assertEqual(metadata["source_frames"], 48000)
                self.assertEqual(len(pcm), 2 * rate)
