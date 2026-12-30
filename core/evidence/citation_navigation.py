"""Retain the cited original and its referring screen through reader actions."""

from urllib.parse import parse_qs, urlsplit, urlunsplit

from django.core import signing
from django.urls import Resolver404, get_script_prefix, resolve, reverse
from django.utils.http import urlencode

from ui.navigation import list_params

SALT = "core.evidence.citation"
MAX_RETURN_LENGTH = 8192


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
            "core:analysis:graph",
            "core:analysis:relationships",
            "core:analysis:detail",
            "core:analysis:sighting_detail",
            "geo:trip_detail",
            "phone:conversation_detail",
            "people:detail",
            "vehicle:detail",
        }
        or destination.kwargs["case_id"] != case_id
        or referring_screen.view_name
        not in {
            "cases:brief_history",
            "cases:brief_revision",
            "cases:brief_walkthrough",
            "cases:digest",
            "cases:follow_up",
            "core:analysis:detail",
            "core:analysis:browse",
            "core:analysis:connections",
            "core:analysis:graph",
            "core:analysis:relationships",
            "core:analysis:report",
            "core:analysis:sighting_detail",
            "core:chat:reply",
            "core:evidence:travel_manifest",
            "core:evidence:assemblyline",
            "core:evidence:chronology",
            "core:evidence:date_review",
            "core:evidence:assignment_review",
            "core:evidence:compare_times",
            "core:evidence:time_comparison",
            "core:important:list",
            "core:working_sets:detail",
            "core:search:results",
            "geo:case_map",
            "geo:trip_detail",
            "people:detail",
            "phone:conversation_detail",
            "phone:reply_quote",
            "vehicle:detail",
        }
        or referring_screen.kwargs["case_id"] != case_id
    ):
        return url
    return _with_return(
        url, signing.dumps([url, origin, label], salt=SALT, compress=True)
    )


def citation_navigation_context(request, *, reader_path=None):
    """Validate a return against the reader, also on its separate POST endpoint."""
    token = request.GET.get("source_return", "")
    if not token or len(token) > MAX_RETURN_LENGTH:
        return {}
    try:
        original, origin, label = signing.loads(token, salt=SALT)
    except signing.BadSignature:
        return {}
    if urlsplit(original).path != (reader_path or request.path):
        return {}
    return {
        "citation_reader_url": _with_return(original, token),
        "citation_back_url": origin,
        "citation_back_label": label,
    }


def record_navigation(request, case_id, *section_pages):
    """Retain one local case search when opening another reader from a profile."""
    context = citation_navigation_context(request)
    params = list_params(request, *section_pages)
    if context:
        token = request.GET["source_return"]
        origin = urlsplit(context["citation_back_url"])
        query = parse_qs(origin.query, keep_blank_values=True)
        # Search targets the bare profile (possibly with a fragment). Reserve
        # space for the profile's own page selection and the next signature.
        if (
            len(token) <= MAX_RETURN_LENGTH // 2
            and origin.path == reverse("core:search:results", args=[case_id])
            and query.get("local_only") == ["1"]
            and "source_return" not in query
            and context["citation_reader_url"].partition("#")[0]
            == _with_return(request.path, token)
        ):
            params["source_return"] = token
    return context, params
