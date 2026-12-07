"""Listen to source intervals before submitting a retained transcription comparison."""

import hashlib
import json
import re
from copy import deepcopy
from uuid import uuid4

from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from audio.analysis.comparison import (
    MAX_REFERENCE_CHARS,
    MAX_TARGET_SECONDS,
    MAX_TARGETS,
    review_clip,
    valid_interval,
    validate_targets,
)
from audio.analysis.sources import _audio_input
from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.execution import available_executions, execution_destination
from core.analysis.manual import start_available_run
from core.analysis.operations import TRANSCRIPTION_COMPARISON
from core.analysis.services import case_run
from core.analysis.source_resolution import resolve_active_inputs
from core.models import AnalysisResult
from core.parser_contract import MAX_TRANSCRIPTION_SECONDS
from core.parsers import preview_slot

REVIEW_SALT = "pandect.transcription-comparison.review"
CONTEXT_SECONDS = 3
REVIEW_LABELS = {
    "speech": "I can make out the words",
    "no_speech": "I hear no speech",
    "unclear": "I hear speech but cannot make out the words",
    "indeterminate": "I cannot tell whether there is speech",
}
GAP_LABELS = {
    "Interval without transcribed text",
    "Unresolved recording interval",
    "Digital-zero prepared audio interval",
    "Digital-zero recording interval",
}


class ListeningForm(forms.Form):
    kind = forms.ChoiceField(
        label="What do you hear in the target?",
        choices=(("", "Choose what you hear"), *REVIEW_LABELS.items()),
    )
    reference = forms.CharField(
        label="Words heard in the target",
        help_text="Enter only words you can hear independently in the target.",
        required=False,
        max_length=MAX_REFERENCE_CHARS,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def clean(self):
        data = super().clean()
        if data.get("kind") == "speech" and not data.get("reference"):
            self.add_error("reference", "Enter the words you can hear in this target.")
        if data.get("kind") not in (None, "speech") and data.get("reference"):
            self.add_error(
                "reference", "Choose the audible words option to enter words."
            )
        return data


def _time(value):
    value = value.strip()
    if not re.fullmatch(r"(?:[0-9]{1,2}:){0,2}[0-9]{1,4}(?:\.[0-9]{1,6})?", value):
        raise ValidationError("Enter a time in seconds or in minutes and seconds.")
    *units, seconds = value.split(":")
    amount = float(seconds)
    if units and (amount >= 60 or (len(units) == 2 and int(units[-1]) >= 60)):
        raise ValidationError("Enter minutes and seconds below 60 in a clock time.")
    return amount + sum(
        int(unit) * 60**index for index, unit in enumerate(reversed(units), 1)
    )


def _label(seconds):
    minutes, millis = divmod(round(seconds * 1000), 60_000)
    return f"{minutes}:{millis / 1000:06.3f}"


def _bounds(start, end, maximum, duration_limit):
    if not valid_interval(start, end, maximum, duration_limit):
        raise ValidationError(
            f"Choose up to {duration_limit:g} seconds within the recording."
        )
    return start, end


def _compare_url(case, run, **query):
    return reverse(
        "core:analysis:transcription_compare", args=[case.pk, run.pk], query=query
    )


def _clip_url(case, run, source, start, end):
    return reverse(
        "core:analysis:transcription_clip",
        args=[case.pk, run.pk, source.id],
        query={"start": f"{start:.6f}", "end": f"{end:.6f}"},
    )


def _playback(case, run, source, start, end, maximum):
    return {
        "start_label": _label(start),
        "end_label": _label(end),
        "play_url": _clip_url(case, run, source, start, end),
        "context_url": _clip_url(
            case,
            run,
            source,
            max(0, start - CONTEXT_SECONDS),
            min(maximum, end + CONTEXT_SECONDS),
        ),
    }


def _recordings(run, case):
    try:
        return [
            source
            for source in resolve_active_inputs(run, case, require_current_review=False)
            if _audio_input(source) and not source.derived_result_id
        ]
    except AnalysisError:
        raise Http404("Recording unavailable.") from None


def _get_source(sources, source_id=None):
    if not source_id and sources:
        return sources[0]
    try:
        return next(source for source in sources if source.id == str(source_id))
    except StopIteration:
        raise Http404("Recording unavailable.") from None


def _retained_choices(result, source):
    rows = []
    for index, item in enumerate(result.data.get("items", [])):
        for anchor in item.get("anchors", []):
            if anchor.get("source_id") != source.id:
                continue
            try:
                start, end = _bounds(
                    anchor.get("start_seconds"),
                    anchor.get("end_seconds"),
                    MAX_TRANSCRIPTION_SECONDS,
                    MAX_TARGET_SECONDS,
                )
            except ValidationError:
                continue
            coarse = item.get("label") == "Coarse transcript candidate"
            gap = item.get("label") in GAP_LABELS or coarse
            rows.append(
                {
                    "index": index,
                    "start": start,
                    "end": end,
                    "start_label": _label(start),
                    "end_label": _label(end),
                    "label": (
                        "Coarse transcript timing"
                        if coarse
                        else "Gap"
                        if gap
                        else "Previously covered interval"
                    ),
                    "gap": gap,
                }
            )
            break
    return sorted(rows, key=lambda row: (row["start"], row["end"]))


def _suggested_intervals(rows):
    def edge(row):
        return any(
            abs(value / 30 - round(value / 30)) < 0.001
            for value in (row["start"], row["end"])
        )

    groups = (
        [row for row in rows if row["gap"] and edge(row)],
        [row for row in rows if row["gap"] and not edge(row)],
        [row for row in rows if row["gap"] and row["end"] - row["start"] < 1],
        [row for row in rows if not row["gap"]],
    )
    selected = []
    for group in groups:
        for row in sorted(group, key=lambda row: row["start"] - row["end"]):
            interval = (row["start"], row["end"])
            if all(
                interval[0] >= end or interval[1] <= start for start, end in selected
            ):
                selected.append(interval)
                break
    return sorted(selected)


def _selected_intervals(query, rows, maximum):
    if query.get("suggest") == "1":
        return _suggested_intervals(rows)
    by_index = {str(row["index"]): (row["start"], row["end"]) for row in rows}
    try:
        chosen = [by_index[index] for index in query.getlist("target")]
    except KeyError:
        raise ValidationError("Choose intervals from the visible recording.") from None
    starts, ends = query.getlist("start"), query.getlist("end")
    if len(starts) != len(ends) or len(starts) > MAX_TARGETS:
        raise ValidationError("Enter a start and end for each custom interval.")
    chosen.extend(
        _bounds(_time(start), _time(end), maximum, MAX_TARGET_SECONDS)
        for start, end in zip(starts, ends, strict=True)
        if start.strip() or end.strip()
    )
    intervals = sorted(set(chosen))
    if not 1 <= len(intervals) <= MAX_TARGETS:
        raise ValidationError(f"Choose one to {MAX_TARGETS} intervals.")
    if any(
        left[1] > right[0]
        for left, right in zip(intervals, intervals[1:], strict=False)
    ):
        raise ValidationError("Choose intervals that do not overlap.")
    return intervals


def _execution(case):
    return available_executions(
        case, TRANSCRIPTION_COMPARISON, {"backend": "gateway"}
    ).get("gateway")


def _execution_key(execution):
    return hashlib.sha256(json.dumps(execution, sort_keys=True).encode()).hexdigest()


def _review_context(case, run, source, intervals, maximum, forms, token, execution):
    return {
        "choose_url": _compare_url(case, run, source=source.id),
        "review_token": signing.dumps(
            token | {"execution": _execution_key(execution)}, salt=REVIEW_SALT
        ),
        "rows": [
            _playback(case, run, source, start, end, maximum) | {"form": form}
            for (start, end), form in zip(intervals, forms, strict=True)
        ],
        "execution": execution,
        "destination_label": execution_destination(execution) if execution else "",
        "submit_available": execution is not None,
        "original_url": source.original_url,
    }


def _load_review(request, case, run):
    try:
        token = signing.loads(
            request.POST.get("review_token", ""), salt=REVIEW_SALT, max_age=3600
        )
    except signing.BadSignature:
        raise Http404("Listening review expired. Select the intervals again.") from None
    if (token.get("actor"), token.get("case"), token.get("run")) != (
        str(request.user.pk),
        str(case.pk),
        str(run.pk),
    ):
        raise Http404("Listening review not found.")
    return token


def _queue_review(request, case, run, source, targets, token, execution):
    selection = {"kind": source.kind, "id": str(source.item.pk)}
    if source.attachment is not None:
        selection["attachment_id"] = str(source.attachment.pk)
    audio_sha256 = (
        source.attachment.audio_sha256 if source.attachment else source.item.sha256
    )
    expected = next(snapshot for snapshot in run.inputs if snapshot["id"] == source.id)
    with transaction.atomic():
        new_run, _ = start_available_run(
            request.user,
            case,
            TRANSCRIPTION_COMPARISON,
            [selection],
            {
                "backend": "gateway",
                "targets": validate_targets(targets),
                "reviewed_run_id": str(run.pk),
                "recording_sha256": audio_sha256,
            },
            execution,
            submission_id=token["submission"],
            previous_run=run,
            batch=None,
        )
        if new_run.inputs != [expected]:
            raise AnalysisError("source_changed")
    return redirect("core:analysis:detail", case.pk, new_run.pk)


def _listen(request, context, source, intervals, maximum, token):
    case, run = context["case"], context["run"]
    posted = request.method == "POST"
    forms = [
        ListeningForm(request.POST if posted else None, prefix=f"review-{index}")
        for index in range(len(intervals))
    ]
    execution = _execution(case)
    if posted and all([form.is_valid() for form in forms]):
        if execution is None:
            context["issue"] = "An approved transcription destination is required."
        elif token["execution"] != _execution_key(execution):
            context["issue"] = (
                "The receiving service changed. Confirm the current destination."
            )
        elif request.POST.get("confirm_audio") != "1":
            context["issue"] = "Confirm the audio transfer to run the comparison."
        else:
            targets = [
                {"start_seconds": start, "end_seconds": end, **form.cleaned_data}
                for (start, end), form in zip(intervals, forms, strict=True)
            ]
            try:
                return _queue_review(
                    request, case, run, source, targets, token, execution
                )
            except ValidationError as error:
                context["issue"] = error.messages[0]
            except AnalysisError as error:
                context["issue"] = error_message(error.code)
    context.update(
        _review_context(case, run, source, intervals, maximum, forms, token, execution)
    )
    return render(request, "audio/analysis/comparison_review.html", context)


@product_login_required
@require_http_methods(["GET", "POST"])
def compare(request, case_id, run_id):
    case = get_case(request.user, case_id, edit=True)
    run = case_run(case, run_id)
    result = AnalysisResult.objects.filter(case=case, run=run).first()
    if run.operation != "transcription" or result is None:
        raise Http404("Saved transcription not found.")
    recordings = _recordings(run, case)
    context = case_context(case, request.user) | {
        "case": case,
        "run": run,
        "compare_url": _compare_url(case, run),
    }
    posted = request.method == "POST"
    token = _load_review(request, case, run) if posted else None
    source = _get_source(
        recordings, token["source"] if posted else request.GET.get("source")
    )
    rows = _retained_choices(result, source)
    if not rows:
        raise Http404("This recording has no saved timing intervals.")
    maximum = max(row["end"] for row in rows)
    if posted:
        try:
            intervals = [
                _bounds(start, end, maximum, MAX_TARGET_SECONDS)
                for start, end in token["intervals"]
            ]
        except ValidationError:
            raise Http404("The reviewed intervals are unavailable.") from None
        return _listen(request, context, source, intervals, maximum, token)
    if request.GET.get("step") == "listen":
        try:
            intervals = _selected_intervals(request.GET, rows, maximum)
        except ValidationError as error:
            context["issue"] = error.messages[0]
        else:
            token = {
                "actor": str(request.user.pk),
                "case": str(case.pk),
                "run": str(run.pk),
                "source": source.id,
                "submission": str(uuid4()),
                "intervals": intervals,
            }
            return _listen(request, context, source, intervals, maximum, token)
    context.update(
        source_id=source.id,
        choices=Paginator(rows, 30).get_page(request.GET.get("page")),
        custom_slots=range(1, MAX_TARGETS + 1),
        source_options=[
            {
                "label": candidate.item.title,
                "url": _compare_url(case, run, source=candidate.id),
                "selected": candidate.id == source.id,
            }
            for candidate in recordings
        ],
        suggest_url=_compare_url(
            case, run, source=source.id, step="listen", suggest="1"
        ),
        pagination_query={"source": source.id},
    )
    if context.get("issue"):
        starts, ends = request.GET.getlist("start"), request.GET.getlist("end")
        context["custom_rows"] = [
            {"index": index + 1, "start": start[:24], "end": end[:24]}
            for index, (start, end) in enumerate(
                zip(starts[:MAX_TARGETS], ends[:MAX_TARGETS], strict=False)
            )
        ]
        selected = set(request.GET.getlist("target"))
        for row in context["choices"]:
            row["selected"] = str(row["index"]) in selected
    return render(request, "audio/analysis/comparison_choose.html", context)


@product_login_required
@require_safe
def clip(request, case_id, run_id, source_id):
    case = get_case(request.user, case_id)
    run = case_run(case, run_id)
    if run.operation not in {"transcription", TRANSCRIPTION_COMPARISON}:
        raise Http404("Recording unavailable.")
    source = _get_source(_recordings(run, case), source_id)
    try:
        start, end = _bounds(
            _time(request.GET.get("start", "")),
            _time(request.GET.get("end", "")),
            MAX_TRANSCRIPTION_SECONDS,
            MAX_TARGET_SECONDS + 2 * CONTEXT_SECONDS,
        )
        with preview_slot(request.user.pk, case.pk):
            content = review_clip(source, start, end)
    except ValidationError:
        raise Http404("Recording interval unavailable.") from None
    except AnalysisError as error:
        response = HttpResponse(
            error_message(error.code),
            content_type="text/plain",
            status=503 if error.code == "preview_busy" else 422,
        )
    else:
        response = HttpResponse(
            content if request.method == "GET" else b"",
            content_type="audio/wav",
        )
        response["Content-Length"] = str(len(content))
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def comparison_result_context(case, run, sources, data):
    comparison = deepcopy(data.get("comparison"))
    if not comparison or len(sources) != 1:
        return None
    source = sources[0]
    original = comparison["original"]
    maximum = original["frames"] / original["sample_rate"]
    for target in comparison["targets"]:
        target.update(
            _playback(
                case,
                run,
                source,
                target["start_seconds"],
                target["end_seconds"],
                maximum,
            )
        )
        target["kind_label"] = REVIEW_LABELS.get(target["kind"], target["kind"])
        labels = {variant["id"]: variant["label"] for variant in target["variants"]}
        for variant in target["variants"]:
            for window in variant["windows"]:
                window["start_label"] = _label(window["start_seconds"])
                window["end_label"] = _label(window["end_seconds"])
                if window.get("error_code"):
                    window["error_message"] = error_message(window["error_code"])
            for candidate in variant["candidates"]:
                candidate.update(
                    _playback(
                        case,
                        run,
                        source,
                        candidate["start_seconds"],
                        candidate["end_seconds"],
                        maximum,
                    )
                )
                candidate["agreement_labels"] = [
                    labels[identifier]
                    for identifier in candidate.get("agrees_with", [])
                    if identifier in labels
                ]
    return comparison


def add_word_playback(case, run, sources, items, retained_items):
    source_by_id = {source.id: source for source in sources}
    for item in items:
        if item.get("label") == "Source unavailable":
            continue
        retained = retained_items[item["index"]]
        if not retained.get("words") or not retained.get("anchors"):
            continue
        source = source_by_id.get(retained["anchors"][0].get("source_id"))
        if source is None:
            continue
        words = []
        for word in retained["words"]:
            if not isinstance(word, dict) or not isinstance(word.get("text"), str):
                continue
            try:
                start, end = _bounds(
                    word.get("start_seconds"),
                    word.get("end_seconds"),
                    MAX_TRANSCRIPTION_SECONDS,
                    MAX_TARGET_SECONDS,
                )
            except ValidationError:
                continue
            words.append(
                word
                | {
                    "start_label": _label(start),
                    "end_label": _label(end),
                    "playback_url": _clip_url(case, run, source, start, end),
                }
            )
        item["words"] = words
