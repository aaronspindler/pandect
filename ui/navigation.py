"""Navigation shared by searchable record lists and original readers."""

from urllib.parse import urlencode

AUDIO_INTERVAL_PATTERN = r"[0-9]{1,10}(?:\.[0-9]{1,9})?,[0-9]{1,10}(?:\.[0-9]{1,9})?"
PASSAGE_PATTERN = r"([0-9]{1,9})-([0-9]{1,9})"


def list_query(request):
    values = {}
    query = request.GET.get("q", "").strip()[:200]
    if query:
        values["q"] = query
    if request.GET.get("page", "").isdigit():
        values["page"] = request.GET["page"]
    return urlencode(values)
