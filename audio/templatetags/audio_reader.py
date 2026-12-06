"""Inline playback only after bounded inspection of the selected recording."""

import re
from urllib.parse import urlsplit

from django import template
from django.http import QueryDict
from django.urls import reverse

from audio.previews import inspect_recording, playback_message
from core.analysis.errors import AnalysisError
from ui.navigation import AUDIO_INTERVAL_PATTERN

register = template.Library()


@register.inclusion_tag("audio/player.html", takes_context=True)
def audio_reader(context, item, attachment=None):
    kind = context.get("kind", "audio") if attachment else "audio"
    result = {
        "label": attachment.original_filename if attachment else item.title,
        "standalone": attachment is None,
    }
    try:
        _, _, parsed = inspect_recording(
            item, actor_id=context["request"].user.pk, kind=kind, attachment=attachment
        )
    except AnalysisError as error:
        return result | {"error": playback_message(error)}
    kwargs = {"case_id": item.case_id, "evidence_id": item.pk}
    route = "core:evidence:audio_play"
    if attachment:
        route = "phone:attachment_play"
        kwargs |= {"kind": kind, "attachment_id": attachment.pk}
    play_url = reverse(route, kwargs=kwargs)
    query = context["request"].GET
    selected_attachment = query.get("audio_attachment")
    if not selected_attachment and (citation := context.get("citation_reader_url")):
        original = urlsplit(citation)
        query = QueryDict(original.query)
        selected_attachment = query.get(
            "audio_attachment"
        ) or original.fragment.removeprefix("attachment-")
    interval = query.get("audio_interval", "")
    if (
        attachment is None or selected_attachment == str(attachment.pk)
    ) and re.fullmatch(AUDIO_INTERVAL_PATTERN, interval):
        play_url += f"#t={interval}"
    return result | {"play_url": play_url, "recording": parsed}
