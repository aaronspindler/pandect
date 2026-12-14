"""Retain the cited original and its referring screen through reader actions."""

from urllib.parse import urlsplit, urlunsplit

from django.core import signing
from django.urls import Resolver404, get_script_prefix, resolve
from django.utils.http import urlencode

SALT = "core.evidence.citation"


def _with_return(url, token):
    parts = urlsplit(url)
    query = urlencode({"source_return": token})
    if parts.query:
        query = f"{parts.query}&{query}"
    return urlunsplit(parts._replace(query=query))


def citation_link(url, origin, case_id, label):
    if not url or not origin:
        return url
    destination_parts = urlsplit(url)
    origin_parts = urlsplit(origin)
    prefix = get_script_prefix()
    if any(
        parts.scheme or parts.netloc or not parts.path.startswith(prefix)
        for parts in (destination_parts, origin_parts)
    ):
        return url
    try:
        destination = resolve("/" + destination_parts.path.removeprefix(prefix))
        referring_screen = resolve("/" + origin_parts.path.removeprefix(prefix))
    except Resolver404:
        return url
    if (
        destination.view_name
        not in {
            "core:evidence:detail",
            "core:analysis:detail",
            "phone:conversation_detail",
            "people:detail",
            "vehicle:detail",
        }
        or destination.kwargs["case_id"] != case_id
        or referring_screen.view_name
        not in {
            "core:analysis:detail",
            "core:analysis:browse",
            "core:analysis:connections",
            "core:analysis:graph",
            "core:analysis:report",
            "core:chat:reply",
            "core:evidence:chronology",
            "core:evidence:date_review",
            "core:important:list",
            "core:search:results",
            "geo:case_map",
            "phone:conversation_detail",
        }
        or referring_screen.kwargs["case_id"] != case_id
    ):
        return url
    return _with_return(
        url, signing.dumps([url, origin, label], salt=SALT, compress=True)
    )


def citation_navigation_context(request):
    token = request.GET.get("source_return", "")
    if not token or len(token) > 8192:
        return {}
    try:
        original, origin, label = signing.loads(token, salt=SALT)
    except signing.BadSignature:
        return {}
    if urlsplit(original).path != request.path:
        return {}
    return {
        "citation_reader_url": _with_return(original, token),
        "citation_back_url": origin,
        "citation_back_label": label,
    }
