"""Read case-scoped, retained audio review data on the original clock."""

import math
import re
from uuid import UUID

from django.conf import settings
from django.db.models import Exists, OuterRef
from django.urls import reverse
from django.utils import formats, timezone

from audio.navigation import audio_passage_url, audio_reader_params
from audio.timeline import TIMELINE_VERSION, valid_timeline
from core.analysis.catalogue import finding_queryset, raw_finding_item
from core.analysis.errors import AnalysisError
from core.analysis.execution import selected_ai_executions
from core.analysis.published import successful_results
from core.analysis.source_resolution import SourceResolutionCache, resolve_inputs
from core.evidence.navigation import collection_params
from core.models import AnalysisFindingSource, AnalysisRun
from core.parser_contract import MAX_AUDIO_SECONDS, MAX_BYTES, MAX_TRANSCRIPTION_SECONDS
from ui.navigation import AUDIO_INTERVAL_PATTERN, PAGE_PATTERN, call_attachment_url

MAX_VERSIONS = 20
MAX_MOMENTS = 50


def recording_snapshot(item, kind, attachment):
    snapshot = {"kind": kind, "evidence_id": str(item.pk), "sha256": item.sha256}
    if attachment is not None:
        snapshot.update(attachment_id=str(attachment.pk), sha256=attachment.sha256)
    return snapshot


def _matching_source_ids(run, snapshot):
    return {
        source["id"]
        for source in run.inputs
        if source.get("attachment_id") == snapshot.get("attachment_id")
        and all(source.get(key) == value for key, value in snapshot.items())
        and source.get("id")
    }


def _recording_rows(result, snapshot, checksum):
    sources = _matching_source_ids(result.run, snapshot)
    for index, row in enumerate(result.data.get("items", [])):
        if not sources.intersection(row.get("source_ids", [])):
            continue
        stored_checksum = row.get("values", {}).get("Audio-byte SHA-256")
        # Older saved transcriptions can rely on their exact original snapshot.
        if stored_checksum is None or stored_checksum == checksum:
            yield index, row, sources


def audio_interval(value):
    if not re.fullmatch(AUDIO_INTERVAL_PATTERN, value):
        return None
    start, end = map(float, value.split(","))
    return {"start": start, "end": end} if start < end else None


def _interval(start, end, duration):
    if (
        type(start) in (int, float)
        and type(end) in (int, float)
        and 0 <= start < end <= duration
        and math.isfinite(end)
    ):
        return {"start": start, "end": end}
    return None


def _anchor_interval(anchors, sources, duration):
    for anchor in anchors:
        if anchor.get("source_id") in sources:
            interval = _interval(
                anchor.get("start_seconds"), anchor.get("end_seconds"), duration
            )
            if interval is not None:
                return interval
    return None


def _time_label(value):
    hours, seconds = divmod(int(value), 3600)
    minutes, seconds = divmod(seconds, 60)
    prefix = f"{hours}:" if hours else ""
    return f"{prefix}{minutes:02d}:{seconds:02d}"


def _reader_query(params):
    query = collection_params(params)
    page = params.get("attachment_page", "")
    if re.fullmatch(PAGE_PATTERN, page):
        query["attachment_page"] = page
    if params.get("info") == "1":
        query["info"] = "1"
    if 0 < len(token := params.get("source_return", "")) <= 8192:
        query["source_return"] = token
    return query


def _reader_url(snapshot, case_id, params, version):
    query = _reader_query(params)
    if version is not None:
        query["audio_transcript"] = str(version)
    if attachment_id := snapshot.get("attachment_id"):
        return call_attachment_url(
            case_id,
            snapshot["kind"],
            snapshot["evidence_id"],
            attachment_id,
            query=query,
        )
    return reverse(
        "core:evidence:detail",
        args=[case_id, snapshot["kind"], snapshot["evidence_id"]],
        query=query,
        fragment="evidence-reader",
    )


def _saved_runs(case, operation, snapshot):
    return AnalysisRun.objects.filter(
        case=case,
        operation=operation,
        inputs__contains=[snapshot],
    ).order_by("-created_at", "-pk")


def timeline_runs(case, snapshot):
    return _saved_runs(case, "audio_metadata", snapshot)


def _status(run, subject):
    if run is None:
        return f"No saved {subject} yet."
    if run.status in {AnalysisRun.Status.QUEUED, AnalysisRun.Status.RUNNING}:
        return f"A {subject} check is in progress."
    if run.status == AnalysisRun.Status.FAILED:
        return f"The latest {subject} check failed."
    if run.status == AnalysisRun.Status.CANCELLED:
        return f"The latest {subject} check was cancelled."
    if run.status == AnalysisRun.Status.UNSUPPORTED:
        return f"This recording is unsupported for {subject}."
    return ""


def saved_timeline(case, runs, snapshot, checksum):
    """Return a compatible published timeline for this exact recording."""
    saved = (
        successful_results(case)
        .filter(
            run__in=runs,
            data__items__contains=[{"timeline": {"version": TIMELINE_VERSION}}],
        )
        .select_related("run")
        .defer("provenance")
        .order_by("-run__created_at", "-run_id")
    )
    for result in saved[:MAX_VERSIONS].iterator(chunk_size=2):
        for _, row, _ in _recording_rows(result, snapshot, checksum):
            timeline = row.get("timeline")
            values = row.get("values", {})
            decoded_duration = values.get("Decoded duration (seconds)")
            if (
                values.get("Audio-byte SHA-256") == checksum
                and valid_timeline(timeline)
                and type(decoded_duration) in (int, float)
                and decoded_duration == timeline["duration_seconds"]
            ):
                return timeline
    return None


def _timeline_context(case, snapshot, checksum, duration, params, editor, supported):
    if duration is None:
        return {}
    runs = timeline_runs(case, snapshot)
    if timeline := saved_timeline(case, runs, snapshot, checksum):
        if not math.isclose(timeline["duration_seconds"], duration, abs_tol=0.005):
            return {"timeline_message": "Saved measurements have a different duration."}
        return {"timeline": timeline, "timeline_message": ""}
    if not supported:
        message = "This recording exceeds the timeline preparation limits."
        return {"timeline_message": message}
    latest = runs.first()
    pending = latest and latest.status in {
        AnalysisRun.Status.QUEUED,
        AnalysisRun.Status.RUNNING,
    }
    context = {
        "timeline_message": _status(latest, "audio timeline")
        or "A playback timeline has not been prepared for this recording.",
    }
    if editor and not pending:
        query = _reader_query(params)
        query.update(audio_reader_params(params))
        if attachment_id := snapshot.get("attachment_id"):
            query["audio_attachment"] = attachment_id
        context["prepare_url"] = reverse(
            "core:evidence:audio_timeline",
            args=[case.pk, snapshot["kind"], snapshot["evidence_id"]],
            query=query,
        )
    return context


def _timed_entry(interval, reader_url, *, playable, cue=None, coarse=False):
    if interval is None:
        return {"start": None, "end": None, "time_label": "", "url": ""}
    return {
        **interval,
        "time_label": _time_label(interval["start"]),
        "url": reader_url(interval=interval, cue=cue) if playable else "",
        "coarse": coarse,
    }


def _transcript_rows(
    result, snapshot, checksum, duration, reader_url, playable, cited, citation
):
    cues = []
    for index, row, sources in _recording_rows(result, snapshot, checksum):
        label = row.get("label", "")
        text = row.get("text", "")
        interval = _anchor_interval(row.get("anchors", []), sources, duration)
        if not (text or interval):
            continue
        matches_citation = (
            cited == str(index)
            and interval is not None
            and citation is not None
            and all(
                math.isclose(interval[key], citation[key], rel_tol=0, abs_tol=1e-9)
                for key in ("start", "end")
            )
        )
        cues.append(
            {
                **_timed_entry(
                    interval,
                    reader_url,
                    playable=playable,
                    cue=index,
                    coarse=label == "Coarse transcript candidate",
                ),
                "index": index,
                "anchor": f"audio-cue-{index}",
                "label": label,
                "text": text,
                "cited": matches_citation,
                "source_ids": sources,
                "uncertain": row.get("values", {})
                .get("Model uncertainty", "")
                .startswith("Review"),
            }
        )
    return sorted(
        cues,
        key=lambda cue: (
            math.inf if cue["start"] is None else cue["start"],
            cue["index"],
        ),
    )


def _transcript_selection(case, snapshot, checksum, params):
    runs = _saved_runs(case, "transcription", snapshot)
    results = (
        successful_results(case)
        .filter(run__in=runs)
        .order_by("-run__created_at", "-run_id")
    )
    options = list(results.values_list("pk", "created_at")[:MAX_VERSIONS])
    pinned = params.get("audio_transcript", "")
    if pinned:
        try:
            result_id = UUID(pinned)
        except ValueError:
            result = None
        else:
            result = (
                results.select_related("run")
                .defer("provenance")
                .filter(pk=result_id)
                .first()
            )
        if result is None or not any(_recording_rows(result, snapshot, checksum)):
            return (
                None,
                options,
                "This saved transcript is unavailable for this recording.",
            )
        if result.pk not in dict(options):
            options.append((result.pk, result.created_at))
        return result, options, ""
    saved = results.select_related("run").defer("provenance")
    newest = None
    for result in saved[:MAX_VERSIONS].iterator(chunk_size=2):
        rows = list(_recording_rows(result, snapshot, checksum))
        if rows and newest is None:
            newest = result
        if any(row.get("text", "").strip() for _, row, _ in rows):
            newest = result
            break
    latest = runs.first()
    if newest is None:
        return None, options, _status(latest, "transcription") or "No saved transcript."
    if newest.pk not in dict(options):
        options.append((newest.pk, newest.created_at))
    message = _status(latest, "transcription")
    return newest, options, message


def _moment_intervals(row, sources, result_id, cues, reader_url, playable):
    intervals = {}
    for anchor in row.get("anchors", []):
        if anchor.get("source_id") not in sources or anchor.get(
            "derived_result_id"
        ) != str(result_id):
            return []
        for extraction in anchor.get("extraction_ranges", []):
            index = extraction.get("finding_index")
            if type(index) is not int or not (cue := cues.get(index)):
                continue
            if not cue["text"] or cue["start"] is None:
                continue
            start, end = extraction.get("start"), extraction.get("end")
            if not (
                type(start) is int
                and type(end) is int
                and 0 <= start < end <= len(cue["text"])
                and any(
                    original.get("source_id") in cue["source_ids"]
                    and original.get("start_seconds") == cue["start"]
                    and original.get("end_seconds") == cue["end"]
                    for original in extraction.get("original_anchors", [])
                )
            ):
                continue
            position = (cue["start"], cue["end"])
            intervals.setdefault(
                position,
                {
                    **_timed_entry(
                        {"start": cue["start"], "end": cue["end"]},
                        reader_url,
                        playable=playable,
                        cue=index,
                        coarse=cue["coarse"],
                    ),
                    "label": cue["time_label"],
                },
            )
    return [intervals[key] for key in sorted(intervals)]


def _moments(case, snapshot, result, cues, reader_url, playable, editor, params):
    source = snapshot | {"result_id": str(result.pk)}
    runs = _saved_runs(case, "content_events", source)
    latest = runs.first()
    if latest is None:
        context = {
            "moments_message": "Key moments have not been analyzed for this version."
        }
        if editor and any(cue["text"].strip() for cue in cues):
            if selected_ai_executions(case, "content_events", {}):
                context["moments_analysis_url"] = _moments_analysis_url(
                    case, snapshot, result, params
                )
            else:
                context["moments_message"] += (
                    " New suggestions require available external text analysis."
                )
        return context
    references = AnalysisFindingSource.objects.filter(
        case=case, finding_id=OuterRef("pk")
    )
    original = {
        "kind": snapshot["kind"],
        "evidence_id": snapshot["evidence_id"],
        "attachment_id": snapshot.get("attachment_id"),
        "source_sha256": snapshot["sha256"],
    }
    candidates = (
        finding_queryset(case, {"method": "content_events"})
        .filter(
            Exists(references.filter(**original)),
            ~Exists(references.exclude(**original)),
            result__run__in=runs,
        )
        .annotate(raw_item=raw_finding_item())
        .select_related("result__run")
        .defer("result__data", "result__provenance")
    )
    cache = SourceResolutionCache(case, with_content=False, active_only=True)
    checked = {}
    indexed = {cue["index"]: cue for cue in cues}
    moments = []
    for finding in candidates[: MAX_MOMENTS + 1]:
        run = finding.result.run
        if run.pk not in checked:
            try:
                resolve_inputs(run, case, require_current_review=False, cache=cache)
                checked[run.pk] = _matching_source_ids(run, source)
            except AnalysisError:
                checked[run.pk] = set()
        row = finding.raw_item or {}
        if row.get("report_only") or not checked[run.pk]:
            continue
        intervals = _moment_intervals(
            row, checked[run.pk], result.pk, indexed, reader_url, playable
        )
        if intervals:
            moments.append(
                {"label": row["label"], "text": row["text"], "intervals": intervals}
            )
    if len(moments) > MAX_MOMENTS:
        return {
            "moments": moments[:MAX_MOMENTS],
            "moments_message": "Showing the first 50 saved key moments.",
        }
    moments.sort(key=lambda moment: moment["intervals"][0]["start"])
    message = _status(latest, "key moment")
    if latest.status == AnalysisRun.Status.PARTIAL:
        message = "Key moments are based on a partial analysis."
    return {
        "moments": moments,
        "moments_message": message
        or ("" if moments else "No supported key moments were found."),
    }


def _moments_analysis_url(case, snapshot, result, params):
    source = ":".join(
        (
            snapshot["kind"],
            snapshot["evidence_id"],
            snapshot.get("attachment_id", "-"),
            str(result.pk),
        )
    )
    return reverse(
        "core:analysis:create",
        args=[case.pk],
        query={
            "operation": "content_events",
            "source": source,
            "return_collection": collection_params(params).urlencode(),
        },
    )


def recording_review(
    item,
    kind,
    attachment,
    *,
    case,
    params,
    editor=False,
    duration=None,
    recording=None,
    source_ok=True,
):
    """Display exact saved recording data without queueing work from a reader GET."""
    snapshot = recording_snapshot(item, kind, attachment)
    checksum = attachment.audio_sha256 if attachment else item.sha256
    citation = audio_interval(params.get("audio_interval", ""))
    context = {"citation_interval": citation}
    if not source_ok:
        return context | {
            "transcript_message": "The saved transcript cannot be verified here.",
            "moments_message": "Key moments are unavailable for this recording.",
        }
    result, options, message = _transcript_selection(case, snapshot, checksum, params)
    result_id = result.pk if result else None
    base_url = _reader_url(snapshot, case.pk, params, result_id)

    def reader_url(*, interval=None, cue=None, version=result_id):
        url = (
            base_url
            if version == result_id
            else _reader_url(snapshot, case.pk, params, version)
        )
        if interval is not None:
            return audio_passage_url(
                url, interval["start"], interval["end"], result_id=version, cue=cue
            )
        return url

    record = attachment if attachment is not None else item
    timeline_supported = recording is None or (
        record.byte_size <= min(MAX_BYTES, settings.PANDECT_ANALYSIS_MAX_BYTES)
        and duration <= MAX_AUDIO_SECONDS
        and recording["frames"]
        * recording["channels"]
        * recording["sample_width_bytes"]
        <= MAX_BYTES
    )
    context |= _timeline_context(
        case,
        snapshot,
        checksum,
        duration,
        params,
        editor and not item.is_archived,
        timeline_supported,
    )
    timeline = context.get("timeline")
    if timeline:
        markers = [
            *timeline["markers"],
            *(
                interval | {"label": "Sustained near-silence"}
                for interval in timeline["quiet"]
            ),
        ]
        context["timeline_markers"] = [
            marker
            | _timed_entry(
                {"start": marker["start"], "end": marker["end"]},
                reader_url,
                playable=True,
            )
            | {"time_label": _range_label(marker)}
            for marker in sorted(markers, key=lambda marker: marker["start"])
        ]
    context["transcript_versions"] = [
        {
            "label": formats.date_format(
                timezone.localtime(created), "SHORT_DATETIME_FORMAT"
            ),
            "url": reader_url(version=version),
            "selected": version == result_id,
        }
        for version, created in options
    ]
    context["transcript_message"] = message
    if result is None:
        return context | {"moments_message": "Key moments need a saved transcript."}
    cues = _transcript_rows(
        result,
        snapshot,
        checksum,
        duration if duration is not None else MAX_TRANSCRIPTION_SECONDS,
        reader_url,
        duration is not None,
        params.get("audio_cue", "") if params.get("audio_transcript") else "",
        citation,
    )
    context["transcript_cues"] = cues
    if not message:
        if not any(cue["text"] for cue in cues):
            context["transcript_message"] = (
                "The saved result contains no transcribed text."
            )
        elif result.run.status == AnalysisRun.Status.PARTIAL:
            context["transcript_message"] = (
                "This saved transcript has partial coverage."
            )
    if item.is_archived:
        return context | {
            "moments_message": "Key moments are unavailable while evidence is archived."
        }
    return context | _moments(
        case, snapshot, result, cues, reader_url, duration is not None, editor, params
    )


def _range_label(marker):
    start = _time_label(marker["start"])
    end = _time_label(marker["end"])
    return start if start == end else f"{start}–{end}"
