"""Inline playback only after bounded inspection of the selected recording."""

from urllib.parse import urlsplit

from django import template
from django.http import QueryDict
from django.urls import reverse

from audio.previews import inspect_recording, playback_message
from audio.reader import audio_interval, recording_review
from core.analysis.errors import AnalysisError
from core.parser_contract import MAX_TRANSCRIPTION_SOURCE_BYTES
from core.parsers import preview_slot
from core.storage import verify_file_contents

register = template.Library()


@register.inclusion_tag("audio/player.html", takes_context=True)
def audio_reader(context, item, attachment=None, *, review=False):
    kind = context.get("kind", "audio") if attachment else "audio"
    request = context["request"]
    params = _recording_params(request, attachment, context.get("citation_reader_url"))
    result = {
        "label": attachment.original_filename if attachment else item.title,
        "standalone": attachment is None,
    }
    source_ok = True
    duration = None
    try:
        _, _, parsed = inspect_recording(
            item, actor_id=request.user.pk, kind=kind, attachment=attachment
        )
    except AnalysisError as error:
        if review and error.code == "input_limit":
            try:
                source_ok = _verify_over_limit(item, attachment, request.user.pk)
            except AnalysisError as integrity_error:
                error = integrity_error
        source_ok = source_ok and error.code not in {
            "source_changed",
            "source_unavailable",
            "retained_file_required",
            "preview_busy",
        }
        result["error"] = playback_message(error)
    else:
        kwargs = {"case_id": item.case_id, "evidence_id": item.pk}
        route = "core:evidence:audio_play"
        if attachment:
            route = "phone:attachment_play"
            kwargs |= {"kind": kind, "attachment_id": attachment.pk}
        play_url = reverse(route, kwargs=kwargs)
        interval = params.get("audio_interval", "")
        if audio_interval(interval):
            play_url += f"#t={interval}"
        result.update(play_url=play_url, recording=parsed)
        duration = parsed["duration_seconds"]
    if review:
        result["review"] = recording_review(
            item,
            kind,
            attachment,
            case=context["case"],
            params=params,
            editor=context.get("can_edit", False),
            duration=duration,
            source_ok=source_ok,
        )
    return result


def _recording_params(request, attachment, citation):
    fields = ("audio_interval", "audio_transcript", "audio_cue")
    query = request.GET
    selected_attachment = query.get("audio_attachment")
    if not selected_attachment and not any(key in query for key in fields) and citation:
        original = urlsplit(citation)
        query = QueryDict(original.query)
        selected_attachment = query.get(
            "audio_attachment"
        ) or original.fragment.removeprefix("attachment-")
    params = request.GET.copy()
    if not citation:
        params.pop("source_return", None)
    for key in fields:
        params.pop(key, None)
        if (
            attachment is None or selected_attachment == str(attachment.pk)
        ) and key in query:
            params[key] = query[key]
    return params


def _verify_over_limit(item, attachment, actor_id):
    # A valid original too large for preview may still have a saved transcript.
    record = attachment or item
    if record.byte_size > MAX_TRANSCRIPTION_SOURCE_BYTES:
        return False
    checksum = attachment.audio_sha256 if attachment else item.sha256
    with preview_slot(actor_id, item.case_id):
        verify_file_contents(record, item.case_id, checksum=checksum)
    return True
