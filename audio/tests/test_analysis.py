"""Actual media decoding plus mocked, schema-checked inference responses."""

import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase

from audio import parsers
from audio.analysis import ai
from audio.analysis.ai import transcription
from audio.analysis.metadata import audio_metadata
from core.analysis.errors import AnalysisError
from core.analysis.tests.testing import file_source, wav_bytes


class AudioAnalysisTests(SimpleTestCase):
    def test_audio_metadata_unknown_supplied_values_and_quality_intervals(self):
        content = wav_bytes(value=0)
        source = file_source(
            content,
            "audio",
            duration=timedelta(seconds=2),
            sample_rate=None,
            channel_count=1,
        )
        result = audio_metadata([source], {})
        metadata = result["items"][0]["values"]
        self.assertEqual(metadata["Decoded duration (seconds)"], 1)
        self.assertEqual(metadata["Supplied sample_rate"], "Unknown")
        self.assertEqual(metadata["Audio-byte SHA-256"], source.item.sha256)
        self.assertEqual(source.item.duration.total_seconds(), 2)
        self.assertEqual(
            result["items"][1]["anchors"],
            [source.anchor(start_seconds=0, end_seconds=1)],
        )
        self.assertEqual(result["items"][1]["label"], "Digital-zero interval")
        clipped = audio_metadata([file_source(wav_bytes(value=32767), "audio")], {})
        self.assertIn("Near-full-scale", clipped["items"][1]["label"])
        with self.assertRaises(AnalysisError) as malformed:
            audio_metadata([file_source(content[:-20], "audio")], {})
        self.assertEqual(malformed.exception.code, "truncated_audio")

    def test_metadata_only_call_and_unsupported_audio_are_not_transcribed(self):
        client = Mock()
        call = file_source(b"unused", "phone-call", duration=None)
        result = transcription([call], {}, client=client)
        self.assertEqual(result["outcome"], "unsupported")
        unsupported = transcription(
            [file_source(b"not a wav", "audio")],
            {},
            client=client,
        )
        self.assertEqual(unsupported["outcome"], "unsupported")
        client.request.assert_not_called()

    def test_long_recording_offsets_and_call_addition_attribution(self):
        source = file_source(wav_bytes(seconds=61), "audio")
        client = Mock()
        client.request.side_effect = [
            {
                "text": text,
                "segments": [{"start": 0, "end": duration, "text": text}],
                "transcription_info": {"language": "en"},
            }
            for text, duration in (
                ("Café names", 30),
                ("overlapping speech candidate", 30),
                ("unclear", 1),
            )
        ]
        result = transcription([source], {}, client=client)
        self.assertEqual(
            [x["anchors"][0]["start_seconds"] for x in result["items"]], [0, 30, 60]
        )
        self.assertEqual(result["items"][-1]["anchors"][0]["end_seconds"], 61)
        self.assertEqual(client.request.call_count, 3)
        addition = SimpleNamespace(**vars(source.item))
        addition.pk = uuid4()
        addition.audio_sha256 = source.item.sha256
        addition.sha256 = "different manifest checksum"
        addition.transcript = "Supplied transcript stays unchanged"
        call_source = replace(source, kind="facetime", attachment=addition)
        call_source.item.duration = timedelta(seconds=80)
        decoded = audio_metadata([call_source], {})
        self.assertEqual(
            decoded["items"][0]["values"]["Audio-byte SHA-256"], addition.audio_sha256
        )
        self.assertEqual(addition.transcript, "Supplied transcript stays unchanged")

    def test_wav_above_42_mib_and_30_minutes_keeps_16_khz(self):
        content = wav_bytes(seconds=1801, rate=16000, value=0)
        source = file_source(content[:-2] + b"\x01\x00", "audio")
        client = Mock()
        client.request.return_value = {
            "text": "Synthetic candidate",
            "segments": [{"start": 0, "end": 1, "text": "Synthetic candidate"}],
        }

        result = transcription([source], {}, client=client)

        client.request.assert_called_once()
        self.assertEqual(result["outcome"], "complete")
        self.assertEqual(len(result["items"]), 61)
        self.assertEqual(
            result["items"][-1]["anchors"],
            [source.anchor(start_seconds=1800, end_seconds=1801)],
        )
        self.assertEqual(
            result["items"][-1]["values"]["Audio-byte SHA-256"], source.item.sha256
        )
        self.assertNotIn("Inference audio", result["items"][-1]["values"])

    def test_transcription_rejects_recordings_over_source_limit_before_open(self):
        source = file_source(wav_bytes(), "audio")
        source.item.byte_size = 64 * 1024 * 1024 + 1
        client = Mock()
        with (
            patch.object(source.item.file.storage, "open") as open_original,
            self.assertRaisesMessage(AnalysisError, "input_limit"),
        ):
            transcription([source], {}, client=client)

        open_original.assert_not_called()
        client.request.assert_not_called()

    def test_zero_after_downmix_is_an_unresolved_interval(self):
        frames = 12000
        content = wav_bytes(rate=frames, channels=2)
        opposite_channels = b"\xc8\x00\x38\xff" * frames
        source = file_source(
            content[: -len(opposite_channels)] + opposite_channels, "audio"
        )
        client = Mock()

        with (
            patch.object(parsers, "MAX_TRANSCRIPTION_PCM_BYTES", frames * 2),
            patch(
                "audio.analysis.ai.run_parser",
                side_effect=lambda operation, content: parsers.parse(
                    operation, content, {}
                ),
            ),
        ):
            result = transcription([source], {}, client=client)

        client.request.assert_not_called()
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(
            result["items"][0]["label"], "Digital-zero prepared audio interval"
        )
        self.assertEqual(
            result["items"][0]["values"]["Inference audio"], "12,000 Hz, mono"
        )

    def test_untranscribed_intervals_remain_partial_and_provider_failure_aborts(self):
        source = file_source(wav_bytes(seconds=31), "audio")
        client = Mock()
        client.request.side_effect = [
            {"text": "Middle", "segments": [{"start": 5, "end": 20, "text": "Middle"}]},
            {"text": "", "segments": []},
        ]
        result = transcription([source], {}, client=client)
        self.assertEqual(result["outcome"], "partial")
        gaps = [
            x
            for x in result["items"]
            if x["label"] == "Interval without transcribed text"
        ]
        self.assertEqual(len(gaps), 2)
        self.assertEqual(gaps[0]["anchors"][0]["start_seconds"], 0)
        self.assertEqual(gaps[1]["anchors"][0]["end_seconds"], 30)
        self.assertEqual(result["metrics"]["Affected chunks"], 2)
        self.assertEqual(result["metrics"]["Uncovered intervals"], 3)
        self.assertEqual(result["metrics"]["Uncovered seconds"], 16)
        client.request.side_effect = [
            {
                "text": "Candidate",
                "segments": [{"start": 0, "end": 30, "text": "Candidate"}],
            },
            AnalysisError("gateway_unavailable"),
        ]
        with self.assertRaises(AnalysisError) as failed:
            transcription([source], {}, client=client)
        self.assertEqual(failed.exception.code, "gateway_unavailable")

    def test_silence_coarse_text_uncertainty_and_invalid_times(self):
        client = Mock()
        silent = transcription(
            [file_source(wav_bytes(value=0), "audio")],
            {},
            client=client,
        )
        self.assertEqual(silent["outcome"], "empty")
        self.assertEqual(silent["metrics"]["Digital-zero seconds at native profile"], 1)
        self.assertEqual(silent["metrics"]["Uncovered seconds"], 0)
        client.request.assert_not_called()
        source = file_source(wav_bytes(), "audio")
        client.request.return_value = {"text": "An uncertain name", "segments": []}
        coarse = transcription([source], {}, client=client)
        self.assertEqual(coarse["outcome"], "partial")
        client.request.return_value = {
            "text": "Name",
            "segments": [{"start": 0, "end": 1, "text": "Name", "avg_logprob": -2}],
        }
        uncertain = transcription([source], {}, client=client)
        self.assertEqual(
            uncertain["items"][0]["values"]["Model uncertainty"],
            "Review uncertain speech",
        )
        client.request.return_value = {
            "text": "bad",
            "segments": [{"start": 0, "end": 9, "text": "bad"}],
        }
        with self.assertRaises(AnalysisError):
            transcription([source], {}, client=client)

    def test_model_timestamp_outside_submitted_audio_is_rejected(self):
        source = file_source(wav_bytes(seconds=0.9975), "audio")
        client = Mock()
        client.request.return_value = {
            "text": "Candidate speech",
            "segments": [{"start": 0, "end": 1, "text": "Candidate speech"}],
        }
        with self.assertRaises(AnalysisError):
            transcription([source], {"backend": "gateway"}, client=client)

    def test_optional_word_timings_stay_with_their_parent_on_the_original_timeline(
        self,
    ):
        source = file_source(wav_bytes(seconds=31), "audio")
        client = Mock()
        client.request.side_effect = [
            {
                "text": "First chunk",
                "segments": [
                    {
                        "start": 0,
                        "end": 30,
                        "text": "First chunk",
                        "words": [{"word": "invalid", "start": 0, "end": 31}],
                    }
                ],
            },
            {
                "text": "Second chunk",
                "segments": [
                    {
                        "start": 0,
                        "end": 1,
                        "text": "Second chunk",
                        "words": [
                            {"word": "Second", "start": 0.125, "end": 0.375},
                            {"word": "too late", "start": 0.375, "end": 2},
                            {"word": " chunk", "start": 0.5, "end": 1},
                        ],
                    }
                ],
            },
        ]
        result = transcription([source], {}, client=client)
        first, second = result["items"]
        self.assertEqual(result["outcome"], "complete")
        self.assertEqual(first["text"], "First chunk")
        self.assertNotIn("words", first)
        self.assertEqual(
            second["anchors"], [source.anchor(start_seconds=30, end_seconds=31)]
        )
        self.assertEqual(
            second["words"],
            [
                {"text": "Second", "start_seconds": 30.125, "end_seconds": 30.375},
                {"text": " chunk", "start_seconds": 30.5, "end_seconds": 31},
            ],
        )

    def test_optional_word_timing_budget_does_not_drop_usable_segment_text(self):
        source = file_source(wav_bytes(), "audio")
        client = Mock()
        segment = {"start": 0, "end": 1, "text": "Synthetic candidate"}
        client.request.return_value = {"text": segment["text"], "segments": [segment]}
        baseline = transcription([source], {}, client=client)
        segment["words"] = [
            {"word": "candidate", "start": i / 20, "end": (i + 1) / 20}
            for i in range(20)
        ]
        limit = len(json.dumps(baseline).encode()) + 100
        with patch.object(ai, "MAX_RESULT_BYTES", limit):
            result = transcription([source], {}, client=client)
        self.assertLessEqual(len(json.dumps(result).encode()), limit)
        self.assertEqual(result["items"], baseline["items"])
        self.assertIn(
            "Some word timings exceeded the retained result size limit.",
            result["warnings"],
        )
