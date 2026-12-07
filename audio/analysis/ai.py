"""Bounded transcription with source attribution and explicit inference routing."""

import base64
import io
import json
import math
import wave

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


def _wav_chunk(pcm, rate, channels):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as chunk:
        chunk.setnchannels(channels)
        chunk.setsampwidth(2)
        chunk.setframerate(rate)
        chunk.writeframes(pcm)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def transcription(sources, parameters, *, client):
    items, warnings = [], []
    unsupported = affected_chunks = supported = uncovered_intervals = 0
    uncovered_seconds = digital_zero_seconds = 0
    total_text = 0
    normalized = False
    word_items = []
    word_bytes = 0
    omitted_words = False
    language = parameters.get("language", "en")
    if language != "en":
        return output(
            "Only the English transcription input profile is supported.",
            outcome="unsupported",
        )
    for source in sources:
        if not _audio_input(source):
            unsupported += 1
            items.append(
                _unsupported(
                    source,
                    "Select an identified retained recording; metadata-only calls "
                    "cannot be transcribed.",
                )
            )
            continue
        content, checksum = read_source(source, operation="audio_transcription")
        metadata, pcm = run_parser("audio_transcription", content)
        del content
        if metadata["status"] == "unsupported":
            unsupported += 1
            items.append(_unsupported(source, metadata["reason"]))
            continue
        supported += 1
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
            normalized = True
        frame_width = channels * 2
        samples = memoryview(pcm)
        for start_frame in range(0, frames, rate * 30):
            if len(items) >= 5000:
                raise AnalysisError("result_limit")
            frame_count = min(rate * 30, frames - start_frame)
            offset, duration = start_frame / rate, frame_count / rate
            interval = source.anchor(
                start_seconds=offset, end_seconds=offset + duration
            )
            chunk = samples[
                start_frame * frame_width : (start_frame + frame_count) * frame_width
            ]
            if not any(chunk):
                coverage = "No inference requested for zero-valued PCM samples"
                if preparation:
                    affected_chunks += 1
                    uncovered_intervals += 1
                    uncovered_seconds += duration
                    coverage = (
                        "Unresolved. Prepared audio has only zero-valued samples."
                    )
                else:
                    digital_zero_seconds += duration
                items.append(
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
                continue
            response = client.request(
                "transcription",
                {
                    "audio": _wav_chunk(chunk, rate, channels),
                    "task": "transcribe",
                    "language": language,
                    "vad_filter": False,
                    "condition_on_previous_text": False,
                },
            )
            text, segments = _segments(response, duration)
            info = response.get("transcription_info", {})
            if not isinstance(info, dict):
                raise AnalysisError("gateway_invalid_response")
            detected = info.get("language", "unknown")
            if not isinstance(detected, str) or len(detected) > 35:
                raise AnalysisError("gateway_invalid_response")
            common = {
                "Language candidate": detected,
                "Requested language": language,
                "Audio-byte SHA-256": checksum,
                "Preparation parser": metadata["version"],
                "Chunk offset (seconds)": offset,
                **preparation,
            }
            if not segments:
                affected_chunks += 1
                uncovered_intervals += 1
                uncovered_seconds += duration
                total_text += len(text.encode())
                if total_text > MAX_TEXT:
                    raise AnalysisError("extracted_text_limit")
                items.append(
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
                continue
            missing = list(_uncovered_intervals(segments, duration))
            uncovered_intervals += len(missing)
            uncovered_seconds += sum(end - start for start, end in missing)
            for start, end in missing:
                items.append(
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
                warnings.append(
                    "A chunk's full text differs from its timed segments; only "
                    "source-timed segment text is retained for search."
                )
            if (
                missing
                or disagreement
                or any(not segment["text"].strip() for segment in segments)
            ):
                affected_chunks += 1
            for segment in segments:
                total_text += len(segment["text"].encode())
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
                        "Average log probability": segment.get(
                            "avg_logprob", "Not supplied"
                        ),
                        "No-speech probability": segment.get(
                            "no_speech_prob", "Not supplied"
                        ),
                    },
                )
                if words := segment.get("words"):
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
                    if word_bytes + size <= MAX_RESULT_BYTES:
                        item["words"] = timings
                        word_items.append((item, size))
                        word_bytes += size
                    else:
                        omitted_words = True
                items.append(item)
            if total_text > MAX_TEXT:
                raise AnalysisError("extracted_text_limit")
            if len(items) > 5000:
                raise AnalysisError("result_limit")
    if normalized:
        warnings.append(
            "Pandect prepared audio as mono at up to "
            f"{TRANSCRIPTION_SAMPLE_RATE // 1000} kHz. "
            "This can reduce speech detail. Timestamps refer to the original."
        )
    warnings.append(
        "Transcription is a candidate reading of English PCM WAV or AAC M4A audio. "
        "Names, accents, overlap and chunk boundaries can introduce errors. "
        "Speakers are not identified or equated with call participants. "
        "Supplied transcripts stay separate. No returned text does not prove silence."
    )
    outcome = (
        "partial"
        if affected_chunks or (supported and unsupported)
        else "unsupported"
        if unsupported
        else "complete"
        if total_text
        else "empty"
    )
    data = output(
        f"Transcribed {supported} supported recordings with "
        "original-timeline interval anchors.",
        items=items,
        metrics={
            "Selected sources": len(sources),
            "Supported recordings": supported,
            "Unsupported inputs": unsupported,
            "Affected chunks": affected_chunks,
            "Uncovered intervals": uncovered_intervals,
            "Uncovered seconds": round(uncovered_seconds, 3),
            "Digital-zero seconds at native profile": round(digital_zero_seconds, 3),
            "UTF-8 text bytes": total_text,
        },
        warnings=warnings,
        outcome=outcome,
    )
    return _fit_word_timings(data, word_items, omitted_words)
