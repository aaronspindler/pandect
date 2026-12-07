"""Synthetic recording measurements and retained timeline validation."""

import io
import struct
import wave

from django.test import SimpleTestCase

from audio.analysis.metadata import audio_metadata
from audio.tests.testing import m4a_bytes
from audio.timeline import MAX_MARKERS, MAX_WAVEFORM_POINTS, valid_timeline
from core.analysis.tests.testing import file_source, wav_bytes
from core.parsers import run_parser


def stereo_recording(*sections):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as recording:
        recording.setparams((2, 2, 8000, 0, "NONE", "not compressed"))
        recording.writeframes(
            b"".join(
                struct.pack("<hh", left, right) * (tenths * 800)
                for tenths, left, right in sections
            )
        )
    return buffer.getvalue()


class RecordingTimelineTests(SimpleTestCase):
    def test_measure_sustained_quiet_and_preserve_each_channel_and_edges(self):
        content = stereo_recording(
            (24, 0, 0),
            (3, 0, 20),  # Faint signal in the right channel only.
            (22, 4, -4),
            (22, 14, -14),  # Would cancel if downmixed to mono.
            (7, 32, 45),
            (10, 0, 0),  # A short pause remains playable.
            (4, 8192, 0),
            (21, 0, 0),
        )
        source = file_source(content, "audio")
        result = audio_metadata([source], {})
        metadata = result["items"][0]
        timeline = metadata["timeline"]
        self.assertTrue(valid_timeline(timeline))
        self.assertEqual(metadata["values"]["Audio-byte SHA-256"], source.item.sha256)
        self.assertEqual(timeline["duration_seconds"], 11.3)
        self.assertEqual(
            timeline["quiet"],
            [
                {"start": 0.2, "end": 2.2},
                {"start": 2.9, "end": 4.7},
                {"start": 9.4, "end": 11.1},
            ],
        )
        self.assertEqual(max(timeline["waveform"]), 0.25)
        self.assertEqual(
            timeline["markers"],
            [{"start": 8.8, "end": 8.9, "label": "Sharp rise in peak level"}],
        )

    def test_limit_waveform_and_markers_without_losing_duration(self):
        content = stereo_recording(*([(1, 0, 0), (9, 32767, 0)] * (MAX_MARKERS + 2)))
        timeline = run_parser("audio", content)["timeline"]
        self.assertTrue(valid_timeline(timeline))
        self.assertEqual(timeline["duration_seconds"], MAX_MARKERS + 2)
        self.assertEqual(len(timeline["waveform"]), MAX_WAVEFORM_POINTS)
        self.assertEqual(len(timeline["markers"]), MAX_MARKERS)
        self.assertEqual(timeline["quiet"], [])
        self.assertEqual(
            timeline["markers"][0],
            {
                "start": 0,
                "end": MAX_MARKERS + 2,
                "label": "Near-full-scale samples",
            },
        )

    def test_aac_has_original_timeline_only_on_local_metadata_path(self):
        content = m4a_bytes(channels=2, rate=44100)
        parsed = run_parser("audio", content)
        timeline = parsed["timeline"]
        self.assertTrue(valid_timeline(timeline))
        self.assertEqual(timeline["duration_seconds"], parsed["duration_seconds"])
        self.assertEqual(timeline["quiet"], [])
        self.assertGreater(max(timeline["waveform"]), 0.1)
        self.assertNotIn("timeline", run_parser("audio_preview", content))
        transcription, _ = run_parser("audio_transcription", content)
        self.assertNotIn("timeline", transcription)

    def test_reject_legacy_and_malformed_timeline_payloads(self):
        timeline = run_parser("audio", wav_bytes(seconds=3))["timeline"]
        self.assertTrue(valid_timeline(timeline))
        for value in (
            None,
            {},
            timeline | {"version": True},
            timeline | {"version": 2},
            timeline | {"duration_seconds": float("inf")},
            timeline | {"waveform": [float("nan")]},
            timeline | {"quiet": [{"start": 1, "end": 5}]},
            timeline | {"quiet": [{"start": 0, "end": 2}, {"start": 1, "end": 3}]},
            timeline | {"quiet": [{"start": 1, "end": 2, "label": "Unexpected"}]},
            timeline | {"markers": [{"start": 1, "end": 2, "label": ""}]},
        ):
            with self.subTest(value=value):
                self.assertFalse(valid_timeline(value))
