"""Bounded transcription with source attribution and explicit inference routing."""

import base64
import json
import math

from audio.pcm import wav_file
from core.analysis.errors import AnalysisError
from core.analysis.result_validation import MAX_RESULT_BYTES
from core.analysis.sources import output
from core.analysis.sources import source_item as _item
from core.analysis.sources import unsupported_source as _unsupported
from core.parser_contract import (
    MAX_TEXT,
    MAX_TRANSCRIPTION_SECONDS,
    TRANSCRIPTION_SAMPLE_RATE,
)
from core.parsers import read_source, run_parser

from .sources import _audio_input


def _number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _phrases(words, duration):
    """Make readable passages from validated words, anchored to their timestamps."""
    phrases = []
    phrase = None
    for word in words:
        if phrase is None or (
            word["start"] - phrase["end"] >= 1
            or word["end"] - phrase["start"] > 12
            or phrase["words"][-1]["text"].rstrip().endswith((".", "?", "!"))
        ):
            phrase = {"start": word["start"], "end": word["end"], "words": []}
            phrases.append(phrase)
        phrase["end"] = max(phrase["end"], word["end"])
        phrase["words"].append(
            {
                "text": word["text"],
                "start": word["start"],
                "end": min(word["end"], duration),
            }
        )
    for phrase in phrases:
        phrase["text"] = " ".join(word["text"] for word in phrase["words"])
        timings = _validated_words(
            phrase.pop("words"), phrase["start"], min(phrase["end"], duration)
        )
        if timings:
            phrase["words"] = timings
    return phrases


def _validated_words(words, start, end):
    """Validate optional timing without weakening the parent segment boundary."""
    if not isinstance(words, list) or len(words) > 2000:
        return []
    previous = start
    validated = []
    for word in words:
        if not isinstance(word, dict):
            continue
        word_start, word_end = word.get("start"), word.get("end")
        text = word.get("word", word.get("text"))
        if (
            type(word_start) not in (int, float)
            or type(word_end) not in (int, float)
            or not previous <= word_start < word_end <= end
            or not isinstance(text, str)
            or not text.strip()
            or len(text) > 256
        ):
            continue
        try:
            text.encode()
        except UnicodeEncodeError:
            continue
        validated.append({"text": text, "start": word_start, "end": word_end})
        previous = word_start
    return validated


def _segments(response, duration, *, tail_rounding=0):
    text = response.get("text")
    if not isinstance(text, str) or len(text.encode()) > MAX_TEXT:
        raise AnalysisError("gateway_invalid_response")
    segments = response.get("segments", [])
    if not isinstance(segments, list) or len(segments) > 2000:
        raise AnalysisError("gateway_invalid_response")
    previous = -1
    normalized = []
    for segment in segments:
        if not isinstance(segment, dict):
            raise AnalysisError("gateway_invalid_response")
        start, end = segment.get("start"), segment.get("end")
        segment_text = segment.get("text")
        if (
            not _number(start)
            or not _number(end)
            or not 0 <= start < min(end, duration)
            or end > duration + tail_rounding
            or start < previous
            or not isinstance(segment_text, str)
            or len(segment_text.encode()) > MAX_TEXT
        ):
            raise AnalysisError("gateway_invalid_response")
        for key in ("avg_logprob", "no_speech_prob", "compression_ratio"):
            if key in segment and not _number(segment[key]):
                raise AnalysisError("gateway_invalid_response")
        if "no_speech_prob" in segment and not 0 <= segment["no_speech_prob"] <= 1:
            raise AnalysisError("gateway_invalid_response")
        previous = start
        if "words" in segment:
            segment = dict(segment)
            timings = _validated_words(segment.pop("words"), start, min(end, duration))
            if timings:
                segment["words"] = timings
        normalized.append(segment)
    return text, (
        _phrases(normalized, duration)
        if response.get("word_timing") is True
        else normalized
    )


def _uncovered_intervals(segments, duration):
    cursor = 0
    for segment in segments:
        if not segment["text"].strip():
            continue
        if segment["start"] > cursor:
            yield cursor, segment["start"]
        cursor = max(cursor, min(segment["end"], duration))
    if cursor < duration:
        yield cursor, duration


def _fit_word_timings(data, word_items, omitted):
    if not word_items and not omitted:
        return data
    notice = "Some word timings exceeded the retained result size limit."
    notice_size = len(json.dumps([notice]).encode())
    size = len(json.dumps(data).encode())
    while word_items and size + (notice_size if omitted else 0) > MAX_RESULT_BYTES:
        item, word_size = word_items.pop()
        del item["words"]
        size -= word_size
        omitted = True
    if omitted and size + notice_size <= MAX_RESULT_BYTES:
        data["warnings"].append(notice)
    return data


def _preparation(metadata, pcm):
    """Validate decoded PCM and preserve both profiles if the parser downmixed."""
    rate, frames = metadata.get("sample_rate"), metadata.get("frames")
    channels = metadata.get("channels")
    if (
        metadata["status"] != "complete"
        or type(rate) is not int
        or not 8000 <= rate <= 48000
        or type(frames) is not int
        or not 0 < frames <= rate * MAX_TRANSCRIPTION_SECONDS
        or type(channels) is not int
        or channels not in {1, 2}
        or metadata.get("sample_width_bytes") != 2
        or len(pcm) != frames * channels * 2
    ):
        raise AnalysisError("parser_failed")
    preparation = {}
    if "source_sample_rate" in metadata:
        source_rate = metadata["source_sample_rate"]
        source_channels = metadata.get("source_channels")
        source_duration = metadata.get("source_duration_seconds")
        if (
            type(source_rate) is not int
            or not 8000 <= source_rate <= 48000
            or (rate, channels) != (min(source_rate, TRANSCRIPTION_SAMPLE_RATE), 1)
            or type(source_channels) is not int
            or source_channels not in {1, 2}
            or not _number(source_duration)
            or not frames / rate <= source_duration <= MAX_TRANSCRIPTION_SECONDS
            or source_duration - frames / rate >= 1 / rate + 1e-9
        ):
            raise AnalysisError("parser_failed")
        source_layout = "mono" if source_channels == 1 else "stereo"
        preparation = {
            "Source audio": f"{source_rate:,} Hz, {source_layout}",
            "Inference audio": f"{rate:,} Hz, mono",
        }
    return preparation


def _chunks(source, metadata, pcm):
    rate, channels, frames = (
        metadata["sample_rate"],
        metadata["channels"],
        metadata["frames"],
    )
    frame_width = channels * 2
    samples = memoryview(pcm)
    for start_frame in range(0, frames, rate * 30):
        frame_count = min(rate * 30, frames - start_frame)
        offset, duration = start_frame / rate, frame_count / rate
        interval = source.anchor(start_seconds=offset, end_seconds=offset + duration)
        chunk = samples[
            start_frame * frame_width : (start_frame + frame_count) * frame_width
        ]
        yield offset, duration, interval, chunk


def transcription_payload(wav, language):
    """Send independent WAV windows with the same speech detection settings."""
    return {
        "audio": base64.b64encode(wav).decode("ascii"),
        "task": "transcribe",
        "language": language,
        "vad_filter": False,
        "condition_on_previous_text": False,
    }


def _transcribe_chunk(client, language, metadata, chunk, duration):
    wav = wav_file(chunk, metadata["sample_rate"], metadata["channels"])
    response = client.request(
        "transcription", transcription_payload(wav.getbuffer(), language)
    )
    text, segments = _segments(response, duration)
    info = response.get("transcription_info", {})
    if not isinstance(info, dict):
        raise AnalysisError("gateway_invalid_response")
    detected = info.get("language", "unknown")
    if not isinstance(detected, str) or len(detected) > 35:
        raise AnalysisError("gateway_invalid_response")
    return text, segments, detected


def _segment_item(source, segment, common, offset, duration):
    uncertain = (
        segment.get("avg_logprob", 0) < -1
        or segment.get("no_speech_prob", 0) > 0.6
        or segment.get("compression_ratio", 0) > 2.4
    )
    item = _item(
        source,
        "Transcript segment candidate",
        text=segment["text"],
        anchors=[
            source.anchor(
                start_seconds=offset + segment["start"],
                end_seconds=offset + min(segment["end"], duration),
            )
        ],
        values={
            **common,
            **(
                {"Model end (seconds)": offset + segment["end"]}
                if segment["end"] > duration
                else {}
            ),
            "Model uncertainty": "Review uncertain speech"
            if uncertain
            else "No low-confidence flag supplied; still unverified",
            "Average log probability": segment.get("avg_logprob", "Not supplied"),
            "No-speech probability": segment.get("no_speech_prob", "Not supplied"),
        },
    )
    return item


class _Transcript:
    """Accumulate coverage and enforce result limits across every selected recording."""

    def __init__(self):
        self.items, self.warnings = [], []
        self.unsupported = self.supported = 0
        self.affected_chunks = self.uncovered_intervals = 0
        self.uncovered_seconds = self.digital_zero_seconds = 0
        self.total_text = 0
        self.normalized = False
        self.word_items = []
        self.word_bytes = 0
        self.omitted_words = False

    def add_recording(self, source, client, language):
        if not _audio_input(source):
            self.unsupported += 1
            self.items.append(
                _unsupported(
                    source,
                    "Select an identified retained recording; metadata-only calls "
                    "cannot be transcribed.",
                )
            )
            return
        content, checksum = read_source(source, operation="audio_transcription")
        metadata, pcm = run_parser("audio_transcription", content)
        del content
        if metadata["status"] == "unsupported":
            self.unsupported += 1
            self.items.append(_unsupported(source, metadata["reason"]))
            return
        self.supported += 1
        preparation = _preparation(metadata, pcm)
        self.normalized |= bool(preparation)
        for offset, duration, interval, chunk in _chunks(source, metadata, pcm):
            if len(self.items) >= 5000:
                raise AnalysisError("result_limit")
            if not any(chunk):
                self._zero_interval(source, checksum, preparation, interval, duration)
                continue
            text, segments, detected = _transcribe_chunk(
                client, language, metadata, chunk, duration
            )
            common = {
                "Language candidate": detected,
                "Requested language": language,
                "Audio-byte SHA-256": checksum,
                "Preparation parser": metadata["version"],
                "Chunk offset (seconds)": offset,
                **preparation,
            }
            if not segments:
                self._coarse_text(source, text, common, interval, duration)
            else:
                self._timed_text(source, text, segments, common, offset, duration)

    def _zero_interval(self, source, checksum, preparation, interval, duration):
        coverage = "No inference requested for zero-valued PCM samples"
        if preparation:
            self.affected_chunks += 1
            self.uncovered_intervals += 1
            self.uncovered_seconds += duration
            coverage = "Unresolved. Prepared audio has only zero-valued samples."
        else:
            self.digital_zero_seconds += duration
        self.items.append(
            _item(
                source,
                "Digital-zero prepared audio interval"
                if preparation
                else "Digital-zero recording interval",
                anchors=[interval],
                values={
                    "Coverage": coverage,
                    "Audio-byte SHA-256": checksum,
                    **preparation,
                },
            )
        )

    def _coarse_text(self, source, text, common, interval, duration):
        self.affected_chunks += 1
        self.uncovered_intervals += 1
        self.uncovered_seconds += duration
        self.total_text += len(text.encode())
        if self.total_text > MAX_TEXT:
            raise AnalysisError("extracted_text_limit")
        self.items.append(
            _item(
                source,
                "Coarse transcript candidate"
                if text.strip()
                else "Unresolved recording interval",
                text=text,
                anchors=[interval],
                values={
                    **common,
                    "Coverage": "Only chunk boundaries available; "
                    "no segment timestamps returned",
                },
            )
        )

    def _timed_text(self, source, text, segments, common, offset, duration):
        missing = list(_uncovered_intervals(segments, duration))
        self.uncovered_intervals += len(missing)
        self.uncovered_seconds += sum(end - start for start, end in missing)
        for start, end in missing:
            self.items.append(
                _item(
                    source,
                    "Interval without transcribed text",
                    anchors=[
                        source.anchor(
                            start_seconds=offset + start,
                            end_seconds=offset + end,
                        )
                    ],
                    values={
                        **common,
                        "Coverage": "Unresolved; no transcription "
                        "does not establish silence or absence of speech",
                    },
                )
            )
        joined = " ".join(segment["text"] for segment in segments)
        disagreement = " ".join(joined.split()) != " ".join(text.split())
        if disagreement:
            self.warnings.append(
                "A chunk's full text differs from its timed segments; only "
                "source-timed segment text is retained for search."
            )
        if (
            missing
            or disagreement
            or any(not segment["text"].strip() for segment in segments)
        ):
            self.affected_chunks += 1
        for segment in segments:
            self.total_text += len(segment["text"].encode())
            item = _segment_item(source, segment, common, offset, duration)
            if words := segment.get("words"):
                self._add_words(item, words, offset)
            self.items.append(item)
        if self.total_text > MAX_TEXT:
            raise AnalysisError("extracted_text_limit")
        if len(self.items) > 5000:
            raise AnalysisError("result_limit")

    def _add_words(self, item, words, offset):
        timings = [
            {
                "text": word["text"],
                "start_seconds": offset + word["start"],
                "end_seconds": offset + word["end"],
            }
            for word in words
        ]
        # The braces count as much as the comma and space in the item.
        size = len(json.dumps({"words": timings}).encode())
        if self.word_bytes + size <= MAX_RESULT_BYTES:
            item["words"] = timings
            self.word_items.append((item, size))
            self.word_bytes += size
        else:
            self.omitted_words = True

    def result(self, selected):
        if self.normalized:
            self.warnings.append(
                "Pandect prepared audio as mono at up to "
                f"{TRANSCRIPTION_SAMPLE_RATE // 1000} kHz. "
                "This can reduce speech detail. Timestamps refer to the original."
            )
        self.warnings.append(
            "Transcription is a candidate reading of English PCM WAV or AAC M4A audio. "
            "Names, accents, overlap and chunk boundaries can introduce errors. "
            "Speakers are not identified or equated with call participants. "
            "Supplied transcripts stay separate. No returned text does not prove "
            "silence."
        )
        outcome = (
            "partial"
            if self.affected_chunks or (self.supported and self.unsupported)
            else "unsupported"
            if self.unsupported
            else "complete"
            if self.total_text
            else "empty"
        )
        data = output(
            f"Transcribed {self.supported} supported recordings with "
            "original-timeline interval anchors.",
            items=self.items,
            metrics={
                "Selected sources": selected,
                "Supported recordings": self.supported,
                "Unsupported inputs": self.unsupported,
                "Affected chunks": self.affected_chunks,
                "Uncovered intervals": self.uncovered_intervals,
                "Uncovered seconds": round(self.uncovered_seconds, 3),
                "Digital-zero seconds at native profile": round(
                    self.digital_zero_seconds, 3
                ),
                "UTF-8 text bytes": self.total_text,
            },
            warnings=self.warnings,
            outcome=outcome,
        )
        return _fit_word_timings(data, self.word_items, self.omitted_words)


def transcription(sources, parameters, *, client):
    language = parameters.get("language", "en")
    if language != "en":
        return output(
            "Only the English transcription input profile is supported.",
            outcome="unsupported",
        )
    transcript = _Transcript()
    for source in sources:
        transcript.add_recording(source, client, language)
    return transcript.result(len(sources))
