"""Original-time recording links and reader state."""

import re
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from django.http import QueryDict

from ui.navigation import AUDIO_INTERVAL_PATTERN, PAGE_PATTERN


def audio_reader_params(query):
    params = {}
    for key in ("audio_attachment", "audio_transcript"):
        try:
            params[key] = str(UUID(query.get(key, "")))
        except ValueError:
            pass
    interval = query.get("audio_interval", "")
    if re.fullmatch(AUDIO_INTERVAL_PATTERN, interval):
        params["audio_interval"] = interval
    cue = query.get("audio_cue", "")
    if "audio_transcript" in params and re.fullmatch(PAGE_PATTERN, cue):
        params["audio_cue"] = cue
    return params


def audio_passage_url(url, start, end, *, result_id=None, cue=None):
    parts = urlsplit(url)
    query = QueryDict(parts.query, mutable=True)
    first, last = (_time_parameter(value) for value in (start, end))
    query["audio_interval"] = f"{first},{last}"
    if result_id is not None:
        query["audio_transcript"] = str(result_id)
        if cue is not None:
            query["audio_cue"] = str(cue)
    return urlunsplit(parts._replace(query=query.urlencode()))


def _time_parameter(value):
    if type(value) is int:
        return str(value)
    rounded = f"{0.0 if value == 0 else value:.9f}".rstrip("0")
    return rounded + "0" if rounded.endswith(".") else rounded
