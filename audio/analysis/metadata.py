"""Decoded recording metadata and numerical signal observations."""

import math

from django.conf import settings

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.analysis.sources import source_item as _item
from core.analysis.sources import unsupported_source as _unsupported
from core.parsers import read_source, run_parser
from core.storage import open_private_file, verify_open_file_contents

from .sources import _audio_input


def inspect_original(source, *, parser=None):
    """Verify the retained recording bytes before any optional decoding."""
    record = source.attachment if source.attachment is not None else source.item
    if not record.file:
        raise AnalysisError("retained_file_required")
    if not 0 < record.byte_size <= settings.PANDECT_MAX_FILE_BYTES:
        raise AnalysisError("input_limit")
    checksum = record.audio_sha256 if source.attachment is not None else record.sha256
    try:
        with open_private_file(record, source.item.case_id) as stream:
            verify_open_file_contents(stream, record.byte_size, checksum)
            if not parser:
                return None, checksum
            stream.seek(0)
            return run_parser(parser, stream), checksum
    except OSError:
        raise AnalysisError("source_unavailable") from None


def audio_metadata(sources, parameters):
    items, warnings = [], []
    supported = 0
    timeline_only = parameters.get("timeline_only") is True
    for source in sources:
        if not _audio_input(source):
            items.append(
                _unsupported(
                    source,
                    "Select a retained audio recording or identified "
                    "call audio addition.",
                )
            )
            continue
        if timeline_only:
            parsed, checksum = inspect_original(source, parser="audio_timeline")
        else:
            content, checksum = read_source(source)
            parsed = run_parser("audio", content)
        if parsed["status"] == "unsupported":
            items.append(_unsupported(source, parsed["reason"]))
            continue
        supported += 1
        values = {
            "Parser": parsed["version"],
            "Audio-byte SHA-256": checksum,
            "Decoded format": parsed["format"],
            "Decoded codec": parsed["codec"],
            "Decoded duration (seconds)": parsed["duration_seconds"],
            "Decoded sample rate (Hz)": parsed["sample_rate"],
            "Decoded channel count": parsed["channels"],
        }
        if not timeline_only:
            values["RMS sample amplitude (16-bit units)"] = parsed[
                "rms_sample_amplitude"
            ]
        if source.kind == "audio":
            for field, key in (
                ("sample_rate", "sample_rate"),
                ("channel_count", "channels"),
                ("duration", "duration_seconds"),
            ):
                supplied = getattr(source.item, field, None)
                if field == "duration" and supplied is not None:
                    supplied = supplied.total_seconds()
                values[f"Supplied {field}"] = (
                    supplied if supplied is not None else "Unknown"
                )
                if supplied is not None and not math.isclose(
                    float(supplied), parsed[key], abs_tol=0.001
                ):
                    warnings.append(
                        f"Supplied and decoded {field} disagree "
                        f"for {source.item.title}."
                    )
        else:
            values["Retained addition ID"] = str(source.attachment.pk)
            values["Reported call duration is not a recording duration"] = (
                source.item.duration.total_seconds()
                if source.item.duration is not None
                else "Unknown"
            )
        metadata = _item(source, "Decoded recording metadata", values=values)
        metadata["timeline"] = parsed["timeline"]
        items.append(metadata)
        for interval in parsed.get("quality_intervals", []):
            label = (
                "Digital-zero interval"
                if interval["digital_zero"]
                else "Near-full-scale sample interval"
            )
            items.append(
                _item(
                    source,
                    label,
                    anchors=[
                        source.anchor(
                            start_seconds=interval["start"], end_seconds=interval["end"]
                        )
                    ],
                    values={
                        "Full-scale sample fraction": interval["full_scale_fraction"],
                        "Basis": "One-second numerical PCM window; "
                        "no speech or event label",
                    },
                )
            )
        if len(items) > 5000:
            raise AnalysisError("result_limit")
    warnings.append(
        "Numerical signal observations are not diagnoses of speech, noise, "
        "editing or dropouts. A digital-zero interval can have several causes. "
        "This bounded decoder supports signed 16-bit PCM WAV and AAC M4A. "
        "M4A signal observations describe the decoded 16-bit samples."
    )
    summary = (
        f"Prepared timelines for {supported} supported recordings."
        if timeline_only
        else f"Decoded technical metadata from {supported} supported recordings."
    )
    return output(
        summary,
        items=items,
        metrics={"Supported recordings": supported, "Selected sources": len(sources)},
        warnings=warnings,
        outcome="complete"
        if supported == len(sources)
        else "partial"
        if supported
        else "unsupported",
    )
