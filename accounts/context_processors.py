"""Account links and registration availability for shared navigation."""

import json
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from allauth.account.adapter import get_adapter
from django.conf import settings
from django.urls import Resolver404, resolve, reverse
from django.urls.converters import UUIDConverter
from django.utils.http import url_has_allowed_host_and_scheme

from config.privacy import private_session
from core.analysis.navigation import ProcessingPage
from socialmedia.navigation import SHERLOCK_SELECTORS
from ui.navigation import AUDIO_INTERVAL_PATTERN, PAGE_PATTERN, PASSAGE_PATTERN

CASE_RETURN_FILTERS = (
    "q",
    "ownership",
    "type",
    "kind",
    "state",
    "view",
    "tab",
    "person",
    "vehicle",
    "vehicle_id",
    "method",
    "finding",
    "history",
    "status",
    "clock",
    "date",
    "day",
    "start",
    "end",
    "from",
    "to",
    "report_day",
)


# These selectors are interpreted by the destination reader. Send the same
# patterns to the browser so an in-place selection and a full visit agree.
# Common list positions can travel with records through several case screens.
COMMON_PAGES = (
    "page",
    "list_page",
    "evidence_page",
    "findings_page",
    "messages_page",
    "message_page",
    "daily_page",
    "trips_page",
    "poi_page",
    "locations_page",
    "reply_page",
    "history_page",
    "important_page",
    "results_page",
)
ROUTE_PAGES = {
    "cases:case_settings": ("invitations_page",),
    "phone:instagram_start": ("reviews", "completed"),
    "core:analysis:processing": tuple(ProcessingPage),
    "core:analysis:report": ("pair_page",),
    "core:analysis:detail": (
        "source_page",
        "layout_page",
        "writer_page",
        "sample_page",
        "excluded_page",
        "ruled_out_page",
    ),
    "core:analysis:create": (
        "sources_page",
        "claim_derived_page",
        "movement_derived_page",
    ),
    "core:chat:reply": ("gaps_page",),
    "core:evidence:chronology": ("originals_page",),
    "core:evidence:detail": ("conversation_list_page", "source_page", "thread_page"),
    "core:evidence:delete": ("review_page",),
    "geo:case_map": ("gap_page",),
    "geo:trip_detail": ("gap_page", "sources_page"),
    "people:detail": ("account_page",),
    "people:writing_style": ("writing_page",),
    "phone:call_history_review": ("earlier_page",),
    "phone:conversation_detail": (
        "analysis_page",
        "conversation_analysis_page",
        "copy_page",
        "return_page",
    ),
    "phone:instance_summaries": ("review_page",),
    "phone:instance_summary": ("review_page",),
    "vehicle:detail": ("gap_page", "imports_page"),
    "vehicle:delete": ("imports_page",),
}
UUID = UUIDConverter.regex
HISTORY_SELECTION = {
    "reviews": "messages",
    "batch": UUID,
    "outcome": "completed|failed",
}
CONVERSATION_SELECTION = {
    **dict.fromkeys(
        ("message", "focus", "instance", "contains", "full_summary", "copies"), UUID
    ),
    "match": PAGE_PATTERN,
    "compare": f"{UUID},{UUID}",
}
AUDIO_SELECTION = {
    "audio_interval": AUDIO_INTERVAL_PATTERN,
    "audio_transcript": UUID,
    "audio_cue": PAGE_PATTERN,
}
CALL_SELECTION = AUDIO_SELECTION | {
    "audio_attachment": UUID,
    "attachment_page": PAGE_PATTERN,
}
EVIDENCE_SELECTION = {
    "audio": AUDIO_SELECTION,
    "phone-call": CALL_SELECTION,
    "facetime": CALL_SELECTION,
    "document": {"document_page": r"(?:[1-9][0-9]?|100)"},
    "text": {"passage": PASSAGE_PATTERN},
    "image": {"message_region": UUID, "message_time_region": UUID},
}


def _reader_selectors(route):
    selectors = dict.fromkeys(
        (*COMMON_PAGES, *ROUTE_PAGES.get(route.view_name, ())), PAGE_PATTERN
    )
    if route.view_name in {
        "phone:conversation_detail",
        "core:analysis:browse",
        "core:analysis:detail",
        "people:detail",
    }:
        selectors["weak"] = "1"
    if route.view_name == "phone:conversation_detail":
        selectors.update(CONVERSATION_SELECTION)
    elif route.view_name == "core:analysis:browse":
        selectors.update(sort="value", evidence=UUID)
    elif route.view_name == "core:analysis:detail":
        selectors.update(HISTORY_SELECTION, processing="1", sample_view="omitted")
    elif route.view_name == "core:search:results":
        selectors.update(
            body_only="1|on",
            whole_words="1|on",
            match_case="1|on",
            timezone=r"[A-Za-z0-9_+./-]{1,100}",
            revision=r"[a-f0-9]{64}",
        )
    elif route.view_name == "core:evidence:packet":
        selectors["important"] = "1"
    elif route.view_name == "core:analysis:processing":
        selectors.update(HISTORY_SELECTION, imports="review")
    elif route.view_name == "core:analysis:report":
        name = route.kwargs["name"]
        if name == "calls":
            selectors.update(
                dict.fromkeys(("participant_id", "other_participant_id"), UUID)
            )
        elif name in {"vehicle-coverage", "vehicle-speed"}:
            selectors["duplicate_row"] = UUID
    elif route.view_name in SHERLOCK_SELECTORS:
        selectors.update(SHERLOCK_SELECTORS[route.view_name])
    elif route.view_name == "core:evidence:detail":
        selectors["info"] = "1"
        selectors.update(EVIDENCE_SELECTION.get(route.kwargs["kind"], {}))
    elif route.view_name in {"geo:case_map", "geo:trip_detail"}:
        selectors["preview"] = UUID
        selectors["mode"] = "day"
    return selectors


def _safe_case_return(destination, route=None):
    case_list = reverse("cases:case_list")
    if not (
        destination.startswith(case_list)
        and url_has_allowed_host_and_scheme(destination, allowed_hosts=set())
    ):
        return ""
    parts = urlsplit(destination)
    if set(unquote(parts.path).replace("\\", "/").split("/")) & {".", ".."}:
        return ""
    if route is None:
        try:
            route = resolve(parts.path)
        except Resolver404:
            return ""
    selectors = _reader_selectors(route)
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parts.query)
            if len(value) <= 500
            and (
                key in CASE_RETURN_FILTERS
                or (key in selectors and re.fullmatch(selectors[key], value))
            )
        ]
    )
    # Returning from account settings must not issue a fresh external search.
    if query and route.view_name == "core:search:results":
        query += "&local_only=1"
    fragment = (
        parts.fragment if re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", parts.fragment) else ""
    )
    return urlunsplit(("", "", parts.path, query, fragment))


def account_case_return(request):
    return _safe_case_return(request.GET.get("return_to", ""))


def registration(request):
    context = {
        "allow_signups": settings.PANDECT_ALLOW_SIGNUPS,
        "private_session": private_session(request),
    }
    route = request.resolver_match
    if context["private_session"]:
        if request.path_info.startswith("/admin/"):
            check = "admin_session_check"
        elif request.path_info.startswith("/accounts/"):
            check = "account_session_check"
        else:
            check = "product_session_check"
        context["session_check_url"] = reverse(check)
    if (
        request.user.is_authenticated
        and route
        and request.method == "GET"
        and request.path.startswith(reverse("cases:case_list"))
    ):
        context.update(
            account_case_location=_safe_case_return(request.get_full_path(), route),
            account_reader_selectors=json.dumps(
                _reader_selectors(route), separators=(",", ":")
            ),
            account_return_filters=" ".join(CASE_RETURN_FILTERS),
        )
    if (
        request.user.is_authenticated
        and route
        and (route.url_name or "").startswith("account_")
    ):
        invitation = get_adapter(request).pending_invitation(request)
        return_to = account_case_return(request)
        context.update(
            account_return=return_to,
            account_return_is_directory=(
                urlsplit(return_to).path == reverse("cases:case_list")
            ),
            account_invitation=invitation,
            account_invitation_switch=(
                route.url_name == "account_logout"
                and bool(invitation)
                and (request.POST.get("next") or request.GET.get("next")) == invitation
            ),
        )
    return context
