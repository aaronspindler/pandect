"""Compare two retained audio files or timed transcripts of one recording."""

from itertools import pairwise
from os.path import commonprefix

from django.db.models.fields.json import KeyTextTransform

from audio.analysis.comparison import MAX_TARGET_SECONDS, valid_interval
from audio.analysis.metadata import inspect_original
from audio.analysis.sources import _audio_input
from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.evidence.queries import text_sha256
from core.models import AnalysisResult

MAX_DIFFERENCES = 500


def with_transcript_digest(results):
    # Keep item order, anchors and exact text together, even on metadata-only reads.
    return results.alias(transcript_items=KeyTextTransform("items", "data")).annotate(
        transcript_sha256=text_sha256("transcript_items")
    )


def pin_transcripts(case, inputs):
    versions = [entry["result_id"] for entry in inputs if entry.get("result_id")]
    if not versions:
        return
    results = AnalysisResult.objects.filter(case=case, run__case=case, pk__in=versions)
    digests = {
        str(pk): digest
        for pk, digest in with_transcript_digest(results).values_list(
            "pk", "transcript_sha256"
        )
    }
    for entry in inputs:
        if entry.get("result_id"):
            entry["transcript_sha256"] = digests.get(entry["result_id"])


def prepare_recordings(sources, prior_results):
    """Qualify each resolved segment using its exact, already loaded result."""
    if len(sources) != 2 or not all(_audio_input(source) for source in sources):
        raise AnalysisError("invalid_recording_pair")
    left, right = sources
    recordings = {
        (source.kind, source.item.pk, getattr(source.attachment, "pk", None))
        for source in sources
    }
    if left.item.case_id != right.item.case_id:
        raise AnalysisError("source_unavailable")
    if not (left.derived_result_id or right.derived_result_id):
        if len(recordings) != 2:
            raise AnalysisError("invalid_recording_pair")
        return
    if len(recordings) != 1 or left.derived_result_id == right.derived_result_id:
        raise AnalysisError("invalid_recording_pair")
    for source in sources:
        result = prior_results.get(source.derived_result_id)
        if result is None or result.run.operation != "transcription":
            raise AnalysisError("invalid_recording_pair")
        checksum = (
            source.attachment.audio_sha256 if source.attachment else source.item.sha256
        )
        # Reference-only resolution supplies no segments and reads no result body.
        for segment in source.segments:
            row = result.data["items"][segment["finding_index"]]
            if row.get("values", {}).get("Audio-byte SHA-256", checksum) != checksum:
                raise AnalysisError("source_changed")
            segment["partial"] = result.run.status == "partial"
            segment["timed"] = (
                row.get("label") == "Transcript segment candidate"
                and bool(row.get("text", "").strip())
                and len(segment["anchors"]) == 1
                and row["source_ids"] == [segment["anchors"][0].get("source_id")]
            )


def _recordings(sources):
    # Use the duplicate report's file-byte domain, including for call additions.
    first, second = (inspect_original(source)[1] for source in sources)
    same = first == second
    label = "Exact recording copy" if same else "Recording bytes differ"
    return output(
        label,
        items=[
            {
                "label": label,
                "text": (
                    "Both files have the same verified audio-byte checksum. "
                    "The two records may share a source."
                    if same
                    else "The files have different audio-byte checksums. "
                    "Shared excerpts, overlap and re-encoding remain unresolved."
                ),
                "source_ids": [source.id for source in sources],
                "anchors": [source.anchor() for source in sources],
                "values": {
                    "First audio-byte SHA-256": first,
                    "Second audio-byte SHA-256": second,
                },
            }
        ],
        metrics={"Exact audio-byte match": same},
    )


def _passages(source, duration):
    """Index only isolated segment intervals. Gaps and coarse rows can overlap."""
    timed = []
    for segment in source.segments:
        for anchor in segment["anchors"]:
            start, end = anchor.get("start_seconds"), anchor.get("end_seconds")
            if valid_interval(start, end, duration, MAX_TARGET_SECONDS):
                timed.append((start, end, segment))

    timed.sort(key=lambda entry: entry[0])
    passages = {}
    previous_end = 0
    for index, (start, end, segment) in enumerate(timed):
        next_start = timed[index + 1][0] if index + 1 < len(timed) else duration
        if previous_end <= start < end <= next_start and segment["timed"]:
            passages[start, end] = segment
        previous_end = max(previous_end, end)
    return passages


def _difference(sources, segments, interval, texts):
    # Keep the first change visible even in segments longer than a reader excerpt.
    offset = max(0, len(commonprefix(texts)) - 100)
    start, end = interval
    return {
        "label": f"Wording differs · {start}–{end} seconds",
        "source_ids": [source.id for source in sources],
        "anchors": [
            source.anchor(start=part["start"] + offset, end=part["end"])
            for source, part in zip(sources, segments, strict=True)
        ],
    }


def compare_recordings(sources, parameters):
    if not sources[0].derived_result_id:
        return _recordings(sources)

    parsed, checksum = inspect_original(sources[0], parser="audio_preview")
    duration = parsed.get("duration_seconds", 0)
    left, right = (_passages(source, duration) for source in sources)
    common = sorted(left.keys() & right.keys())
    items = []
    differences = 0
    for interval in common:
        segments = left[interval], right[interval]
        texts = [
            source.text[part["start"] : part["end"]]
            for source, part in zip(sources, segments, strict=True)
        ]
        if texts[0].strip() == texts[1].strip():
            continue
        differences += 1
        if len(items) < MAX_DIFFERENCES:
            items.append(_difference(sources, segments, interval, texts))

    warnings = []
    skipped = [len(source.segments) - len(common) for source in sources]
    if not duration:
        warnings.append("The original recording has no supported playback timeline.")
    if not common or any(skipped):
        warnings.append(
            "Unaligned passages were excluded. Only unique, non-overlapping "
            "segments with the same start and end in both versions can be compared."
        )
    if common and (
        common[0][0] > 0
        or common[-1][1] < duration
        or any(a[1] < b[0] for a, b in pairwise(common))
    ):
        warnings.append(
            "The aligned intervals cover only part of the recording. "
            "Wording outside them is unknown."
        )
    if any(part["partial"] for source in sources for part in source.segments):
        warnings.append("At least one saved transcript has partial coverage.")
    if differences > MAX_DIFFERENCES:
        warnings.append(
            f"Showing the first {MAX_DIFFERENCES} differences in time order."
        )
    return output(
        f"Wording differs in {differences} of {len(common)} aligned intervals."
        if common
        else "Transcripts unaligned. No recording interval supports a comparison.",
        items=items,
        metrics={
            "Audio-byte SHA-256": checksum,
            "Aligned intervals": len(common),
            "Wording differences": differences,
            "Unaligned entries in first version": skipped[0],
            "Unaligned entries in second version": skipped[1],
        },
        warnings=warnings,
        outcome="partial" if warnings else "complete",
    )
