"""Compare excerpt bandwidth and placement against a blind listening review."""

import base64
import hashlib
import io
import math
import re
import unicodedata
import wave
from collections import defaultdict
from itertools import pairwise

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.parser_contract import MAX_TRANSCRIPTION_SECONDS, TRANSCRIPTION_SAMPLE_RATE
from core.parsers import read_source, run_parser

from .ai import _segments
from .sources import _audio_input

MAX_TARGETS = 6
MAX_TARGET_SECONDS = 30
MAX_REFERENCE_CHARS = 500
REVIEW_KINDS = ("speech", "no_speech", "unclear", "indeterminate")
VARIANTS = (
    ("grid_8k", "8 kHz · original windows", 8000),
    ("grid_16k", "16 kHz · original windows", TRANSCRIPTION_SAMPLE_RATE),
    ("centered_16k", "16 kHz · centered window", TRANSCRIPTION_SAMPLE_RATE),
)
_WINDOW_SECONDS = 30
_MAX_CANDIDATE_CHARS = 4000
_MAX_CANDIDATES = 500
_MAX_SCORE_WORDS = 500
_TOKEN = re.compile(r"[^\W_]+(?:'[^\W_]+)*")


def valid_interval(start, end, maximum, duration_limit):
    # Decimal timestamps can straddle a floating-point rounding boundary.
    return (
        type(start) in (int, float)
        and type(end) in (int, float)
        and 0 <= start < end <= maximum
        and start + 0.001 - 1e-7 <= end <= start + duration_limit + 1e-7
    )


def validate_targets(targets):
    """Accept independently reviewed, disjoint intervals in original time."""
    if not isinstance(targets, list) or not 0 < len(targets) <= MAX_TARGETS:
        raise AnalysisError("invalid_audio_comparison")
    selected = []
    for target in targets:
        if not isinstance(target, dict):
            raise AnalysisError("invalid_audio_comparison")
        start, end = target.get("start_seconds"), target.get("end_seconds")
        kind, reference = target.get("kind"), target.get("reference", "")
        if (
            not valid_interval(
                start, end, MAX_TRANSCRIPTION_SECONDS, MAX_TARGET_SECONDS
            )
            or kind not in REVIEW_KINDS
            or not isinstance(reference, str)
            or len(reference) > MAX_REFERENCE_CHARS
            or (not _tokens(reference) if kind == "speech" else bool(reference.strip()))
        ):
            raise AnalysisError("invalid_audio_comparison")
        selected.append(
            {
                "start_seconds": start,
                "end_seconds": end,
                "kind": kind,
                "reference": reference.strip(),
            }
        )
    ordered = sorted(selected, key=lambda target: target["start_seconds"])
    if any(
        left["end_seconds"] > right["start_seconds"]
        for left, right in pairwise(ordered)
    ):
        raise AnalysisError("invalid_audio_comparison")
    return selected


def _tokens(text):
    return _TOKEN.findall(
        unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    )


def _read_recording(source):
    if not _audio_input(source):
        raise AnalysisError("retained_file_required")
    return read_source(source, operation="audio_transcription")


def _prepare(content, rate):
    metadata, pcm = run_parser(
        "audio_transcription", content, options={"comparison_rate": rate}
    )
    if metadata.get("status") == "unsupported":
        raise AnalysisError("invalid_audio_comparison")
    frames = metadata.get("frames")
    source_rate = metadata.get("source_sample_rate", rate)
    source_channels = metadata.get("source_channels", 1)
    source_frames = metadata.get("source_frames", frames)
    if (
        metadata.get("status") != "complete"
        or metadata.get("sample_rate") != rate
        or metadata.get("channels") != 1
        or metadata.get("sample_width_bytes") != 2
        or type(frames) is not int
        or not 0 < frames <= rate * MAX_TRANSCRIPTION_SECONDS
        or len(pcm) != 2 * frames
        or type(source_rate) is not int
        or not 8000 <= source_rate <= 48000
        or type(source_channels) is not int
        or source_channels not in (1, 2)
        or type(source_frames) is not int
        or not 0 < source_frames <= source_rate * MAX_TRANSCRIPTION_SECONDS
        or frames != source_frames * rate // source_rate
        or not isinstance(metadata.get("version"), str)
    ):
        raise AnalysisError("parser_failed")
    return (
        pcm,
        {
            "sample_rate": source_rate,
            "channels": source_channels,
            "frames": source_frames,
        },
        metadata["version"],
    )


def _frame_interval(start, end, rate, frames):
    first = math.floor(start * rate + 1e-7)
    last = min(frames, math.ceil(end * rate - 1e-7))
    if not 0 <= first < last <= frames:
        raise AnalysisError("invalid_audio_comparison")
    return first, last


def _wav(pcm, rate, first, last):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output_file:
        output_file.setnchannels(1)
        output_file.setsampwidth(2)
        output_file.setframerate(rate)
        output_file.writeframes(memoryview(pcm)[2 * first : 2 * last])
    return buffer.getvalue()


def review_clip(source, start_seconds, end_seconds):
    """Make a checksum-verified playback clip from the selected original."""
    if not valid_interval(
        start_seconds, end_seconds, MAX_TRANSCRIPTION_SECONDS, MAX_TARGET_SECONDS + 6
    ):
        raise AnalysisError("invalid_audio_comparison")
    content, _ = _read_recording(source)
    rate = TRANSCRIPTION_SAMPLE_RATE
    pcm, original, _ = _prepare(content, rate)
    end = min(end_seconds, original["frames"] / original["sample_rate"])
    return _wav(pcm, rate, *_frame_interval(start_seconds, end, rate, len(pcm) // 2))


def _windows(target, rate, frames, *, centered):
    first, last = _frame_interval(
        target["start_seconds"], target["end_seconds"], rate, frames
    )
    width = _WINDOW_SECONDS * rate
    if centered:
        left = min(max(0, (first + last - width) // 2), max(0, frames - width))
        return [(left, min(frames, left + width))]
    return [
        (left, min(frames, left + width))
        for left in range(first // width * width, last, width)
    ]


def _request(client, pcm, rate, window, original):
    first, last = window
    wav = _wav(pcm, rate, first, last)
    source_rate = original["sample_rate"]
    details = {
        "start_seconds": first / rate,
        "end_seconds": last / rate,
        "first_frame": first,
        "last_frame": last,
        "source_start_frame": first * source_rate // rate,
        "source_end_frame": (last * source_rate + rate - 1) // rate,
        "sha256": hashlib.sha256(wav).hexdigest(),
    }
    try:
        response = client.request(
            "transcription",
            {
                "audio": base64.b64encode(wav).decode("ascii"),
                "task": "transcribe",
                "language": "en",
                "vad_filter": False,
                "condition_on_previous_text": False,
            },
        )
        text, segments = _segments(response, (last - first) / rate)
    except AnalysisError as error:
        if error.code not in {
            "gateway_invalid_response",
            "gateway_provider_failure",
            "gateway_rate_limit",
            "gateway_unavailable",
        }:
            raise
        details["error_code"] = error.code
        text, segments = "", []
    if isinstance(receipt := getattr(client, "last_receipt_id", None), str):
        details["gateway_request_id"] = receipt
    return details, text, segments


def _candidate(text, start, end, timing):
    return {
        "text": text,
        "start_seconds": start,
        "end_seconds": end,
        "timing": timing,
    }


def _segment_candidates(segment, offset, start, end):
    left, right = offset + segment["start"], offset + segment["end"]
    if not (left < end and right > start) or not _tokens(segment["text"]):
        return []
    words = segment.get("words", [])
    if words and _tokens(" ".join(word["text"] for word in words)) == _tokens(
        segment["text"]
    ):
        candidates = []
        for word in words:
            left, right = offset + word["start"], offset + word["end"]
            if left < end and right > start:
                timing = "word" if start <= left and right <= end else "boundary"
                candidates.append(_candidate(word["text"], left, right, timing))
        return candidates
    timing = "segment" if start <= left and right <= end else "boundary"
    return [_candidate(segment["text"], left, right, timing)]


def _candidates(target, replies):
    """Retain candidates while distinguishing those with enough timing to score."""
    start, end = target["start_seconds"], target["end_seconds"]
    candidates = []
    seen = defaultdict(list)
    text_chars = 0
    for window, text, segments in replies:
        offset = window["start_seconds"]
        if segments:
            rows = [
                row
                for segment in segments
                for row in _segment_candidates(segment, offset, start, end)
            ]
            # Provider text may contain words with no usable segment timestamp.
            text_tokens = _tokens(text)
            if text_tokens and text_tokens != _tokens(
                " ".join(segment["text"] for segment in segments)
            ):
                rows.append(_candidate(text, offset, window["end_seconds"], "chunk"))
        elif text.strip():
            rows = [_candidate(text, offset, window["end_seconds"], "chunk")]
        else:
            rows = []
        for row in rows:
            key = (row["timing"], tuple(_tokens(row["text"])))
            if any(_same_span(row, prior) for prior in seen[key]):
                continue
            text_chars += len(row["text"])
            if len(candidates) >= _MAX_CANDIDATES or text_chars > _MAX_CANDIDATE_CHARS:
                raise AnalysisError("result_limit")
            candidates.append(row)
            seen[key].append(row)
            row["window_sha256"] = window["sha256"]
            row["window_start_seconds"] = offset
    return sorted(
        candidates, key=lambda row: (row["start_seconds"], row["end_seconds"])
    )


def _word_edits(reference, candidate):
    """Levenshtein counts and the matched reference positions for comparison."""
    if len(candidate) > _MAX_SCORE_WORDS:
        raise AnalysisError("result_limit")
    distance = [list(range(len(candidate) + 1))]
    for i, word in enumerate(reference, 1):
        row = [i]
        for j, heard in enumerate(candidate, 1):
            row.append(
                min(
                    distance[-1][j] + 1,
                    row[-1] + 1,
                    distance[-1][j - 1] + (word != heard),
                )
            )
        distance.append(row)
    matches = set()
    added = removed = changed = 0
    i, j = len(reference), len(candidate)
    while i or j:
        if (
            i
            and j
            and distance[i][j]
            == distance[i - 1][j - 1] + (reference[i - 1] != candidate[j - 1])
        ):
            if reference[i - 1] == candidate[j - 1]:
                matches.add(i - 1)
            else:
                changed += 1
            i -= 1
            j -= 1
        elif i and distance[i][j] == distance[i - 1][j] + 1:
            removed += 1
            i -= 1
        else:
            added += 1
            j -= 1
    return {
        "insertions": added,
        "deletions": removed,
        "substitutions": changed,
        "reference_words": len(reference),
    }, matches


def _score(target, candidates):
    if target["kind"] not in {"speech", "no_speech"}:
        return "no_reference", None, None
    if any(row["timing"] in {"boundary", "chunk"} for row in candidates):
        return "unclear_timing", None, None
    score, matches = _word_edits(
        _tokens(target["reference"]),
        [token for row in candidates for token in _tokens(row["text"])],
    )
    return "scored", score, matches


def _same_span(left, right):
    overlap = min(left["end_seconds"], right["end_seconds"]) - max(
        left["start_seconds"], right["start_seconds"]
    )
    shortest = min(
        left["end_seconds"] - left["start_seconds"],
        right["end_seconds"] - right["start_seconds"],
    )
    return overlap >= shortest / 2


def _overlap_agreements(variants):
    """Mark exact wording at intersecting original times without combining it."""
    indexed = {}
    for variant in variants:
        words = defaultdict(list)
        for row in variant["candidates"]:
            if row["timing"] in {"word", "segment"}:
                words[tuple(_tokens(row["text"]))].append(row)
        indexed[variant["id"]] = words
    for identifier, words in indexed.items():
        for tokens, group in words.items():
            for row in group:
                row["agrees_with"] = [
                    other
                    for other, index in indexed.items()
                    if other != identifier
                    and any(
                        (
                            candidate["window_sha256"] != row["window_sha256"]
                            or candidate["window_start_seconds"]
                            != row["window_start_seconds"]
                        )
                        and _same_span(row, candidate)
                        for candidate in index.get(tokens, ())
                    )
                ]


def compare_transcription(sources, parameters, *, client, report_progress=None):
    """Retain an isolated comparison without publishing candidates as findings."""
    targets = validate_targets(parameters.get("targets"))
    if len(sources) != 1:
        raise AnalysisError("invalid_audio_comparison")
    source = sources[0]
    content, checksum = _read_recording(source)
    if parameters.get("recording_sha256", checksum) != checksum:
        raise AnalysisError("source_changed")
    pcm8, original8, parser8 = _prepare(content, 8000)
    pcm16, original, parser16 = _prepare(content, TRANSCRIPTION_SAMPLE_RATE)
    del content
    if original8 != original:
        raise AnalysisError("parser_failed")
    if any(
        target["end_seconds"] > original["frames"] / original["sample_rate"]
        for target in targets
    ):
        raise AnalysisError("invalid_audio_comparison")

    prepared = {8000: (pcm8, parser8), TRANSCRIPTION_SAMPLE_RATE: (pcm16, parser16)}
    cached = {}
    totals = [
        {
            "id": identifier,
            "label": label,
            "scored_targets": 0,
            "insertions": 0,
            "deletions": 0,
            "substitutions": 0,
            "reference_words": 0,
            "reviewed_no_speech_insertions": 0,
            "scored_no_speech_targets": 0,
            "recovered_words": 0,
            "lost_words": 0,
            "baseline_comparisons": 0,
        }
        for identifier, label, _ in VARIANTS
    ]
    for index, target in enumerate(targets, 1):
        variants = []
        baseline = None
        for (identifier, label, rate), total in zip(VARIANTS, totals, strict=True):
            pcm, parser_version = prepared[rate]
            replies = []
            for window in _windows(
                target, rate, len(pcm) // 2, centered=identifier == "centered_16k"
            ):
                key = rate, window
                if key not in cached:
                    cached[key] = _request(client, pcm, rate, window, original)
                replies.append(cached[key])
            candidates = _candidates(target, replies)
            status, score, matches = (
                ("unavailable", None, None)
                if any("error_code" in window for window, _, _ in replies)
                else _score(target, candidates)
            )
            if identifier == "grid_8k":
                baseline = matches
            if score is not None:
                for key, value in score.items():
                    total[key] += value
                total["scored_targets"] += 1
                if target["kind"] == "no_speech":
                    total["reviewed_no_speech_insertions"] += score["insertions"]
                    total["scored_no_speech_targets"] += 1
                if identifier != "grid_8k" and baseline is not None:
                    score["recovered_words"] = len(matches - baseline)
                    score["lost_words"] = len(baseline - matches)
                    total["recovered_words"] += score["recovered_words"]
                    total["lost_words"] += score["lost_words"]
                    total["baseline_comparisons"] += 1
            variants.append(
                {
                    "id": identifier,
                    "label": label,
                    "rate": rate,
                    "preparation_parser": parser_version,
                    "windows": [reply[0] for reply in replies],
                    "candidates": candidates,
                    "score": score,
                    "status": status,
                }
            )
        _overlap_agreements(variants)
        target["variants"] = variants
        if report_progress is not None:
            report_progress(index * 90 // len(targets))
    unresolved = sum(
        variant["status"] == "unclear_timing"
        for target in targets
        for variant in target["variants"]
    )
    unavailable = sum("error_code" in window for window, _, _ in cached.values())
    return output(
        "Compared audio prepared at 8 and 16 kHz from one retained recording.",
        metrics={
            "Reviewed intervals": len(targets),
            "Distinct inference windows": len(cached),
            "Alternatives with unclear timing": unresolved,
            "Unavailable inference windows": unavailable,
        },
        warnings=[
            "Agreement between candidates helps locate words for review. "
            "Check candidate text against the original audio."
        ],
        outcome="partial" if unresolved or unavailable else "complete",
    ) | {
        "comparison": {
            "source_id": str(source.id),
            "audio_sha256": checksum,
            "original": original,
            "targets": targets,
            "totals": totals,
        }
    }
