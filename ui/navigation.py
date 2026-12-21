"""Navigation shared by searchable record lists and original readers."""

import re
from urllib.parse import urlencode

from django.urls import reverse

PAGE_PATTERN = r"[0-9]{1,9}"
AUDIO_INTERVAL_PATTERN = r"[0-9]{1,10}(?:\.[0-9]{1,9})?,[0-9]{1,10}(?:\.[0-9]{1,9})?"
PASSAGE_PATTERN = r"([0-9]{1,9})-([0-9]{1,9})"


def call_attachment_url(case_id, kind, evidence_id, attachment_id, *, query=None):
    params = query.copy() if query is not None else {}
    params["audio_attachment"] = str(attachment_id)
    return reverse(
        "core:evidence:detail",
        args=[case_id, kind, evidence_id],
        query=params,
        fragment=f"attachment-{attachment_id}",
    )


def list_params(request, *section_pages):
    values = {}
    query = request.GET.get("q", "").strip()[:200]
    if query:
        values["q"] = query
    for key in ("page", *section_pages):
        if re.fullmatch(PAGE_PATTERN, request.GET.get(key, "")):
            values[key] = request.GET[key]
    return values


def list_query(request):
    return urlencode(list_params(request))
