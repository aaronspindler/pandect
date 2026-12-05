"""Navigation shared by searchable record lists and original readers."""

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


def list_params(request):
    values = {}
    query = request.GET.get("q", "").strip()[:200]
    if query:
        values["q"] = query
    if request.GET.get("page", "").isdigit():
        values["page"] = request.GET["page"]
    return values


def list_query(request):
    return urlencode(list_params(request))
