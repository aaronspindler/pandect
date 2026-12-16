"""Investigator-facing passage search and private index recovery."""

from datetime import date, datetime, time, timedelta
from itertools import islice
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.contrib import messages
from django.db import DatabaseError
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe
from django.views.decorators.vary import vary_on_headers

from cases.external import external_services_allowed
from cases.permissions import case_context, get_case, get_case_for_verified_user
from config.access import product_login_required
from core.evidence.citation_navigation import citation_link
from core.evidence_chat.corpus import quote_text

from . import exact
from .cloudflare import HostedSearchError
from .discovery import literal_query, passage_url
from .hosted import passages, preview_index
from .indexing import (
    INDEX_LABELS,
    nudge_case_search,
    recheck_case_search,
    resume_case_search,
    search_index_state,
    search_index_status,
)
from .material import kind_label
from .notices import NOTICES, coverage_notice, search_notice
from .sources import TYPE_CHOICES

SEARCH_FILTER_FIELDS = ("type", "start", "end")
CASE_RESULT_LIMIT = 30


class SearchForm(forms.Form):
    q = forms.CharField(
        max_length=200,
        strip=False,
        required=False,
        widget=forms.TextInput(attrs={"id": "case-search-query"}),
    )
    type = forms.ChoiceField(
        label="Record type",
        required=False,
        choices=[
            ("", "All records"),
            *TYPE_CHOICES,
        ],
    )
    start = forms.DateField(
        label="From date",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    end = forms.DateField(
        label="Through date",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    timezone = forms.CharField(required=False, max_length=100, widget=forms.HiddenInput)
    whole_words = forms.BooleanField(label="Whole words", required=False)
    match_case = forms.BooleanField(label="Match case", required=False)
    body_only = forms.BooleanField(label="Message bodies only", required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["form"] = "case-search"

    def clean_q(self):
        return literal_query(self.cleaned_data["q"])

    def clean_timezone(self):
        zone = self.cleaned_data["timezone"]
        try:
            return ZoneInfo(zone) if zone else timezone.get_current_timezone()
        except ValueError, ZoneInfoNotFoundError:
            raise forms.ValidationError(
                "Clear the filters to reset the time zone."
            ) from None

    def clean(self):
        values = super().clean()
        if (
            values.get("start")
            and values.get("end")
            and values["start"] > values["end"]
        ):
            self.add_error("end", "Choose an end date on or after the start date.")
        if values.get("body_only"):
            if values.get("type") not in ("", "text-message"):
                self.add_error("body_only", "Choose Messages or All records.")
            else:
                values["type"] = "text-message"
        return values

    def params(self, *, paging=False):
        keys = set(self.fields)
        if paging:
            keys.update(("page", "revision"))
        return {
            key: value for key, value in self.data.items() if value and key in keys
        } | {"q": self.cleaned_data["q"]}

    def exact_options(self):
        return {
            "filters": self.filters(),
            "whole_words": self.cleaned_data["whole_words"],
            "match_case": self.cleaned_data["match_case"],
            "body_only": self.cleaned_data["body_only"],
        }

    def filters(self):
        start, end = self.cleaned_data["start"], self.cleaned_data["end"]
        zone = self.cleaned_data["timezone"]
        return {
            "record_type": self.cleaned_data["type"],
            "start": timezone.make_aware(datetime.combine(start, time.min), zone)
            if start
            else None,
            "end": timezone.make_aware(
                datetime.combine(end + timedelta(days=1), time.min), zone
            )
            if end and end < date.max
            else None,
        }


def _rows(case, matches, query, params, *, literal=False):
    # Opening a reader and returning to these results must never forward a query.
    origin = reverse(
        "core:search:results", args=[case.pk], query={**params, "local_only": "1"}
    )
    rows = []
    for found, start, text in matches:
        loc = found.locator
        url = passage_url(case, found, start, text, query)
        row = {
            "title": loc["label"],
            "url": citation_link(url, origin, case.pk, "Back to case search"),
            "label": kind_label(loc),
            "origin": exact.origin_label(loc),
            "message": found.message,
            "message_metadata": found.message and start >= loc["metadata_start"],
            "excerpt": quote_text(loc, start, text, 360),
        }
        if not literal and loc["surface"] == "original" and loc["kind"] == "text":
            if url != found.url:
                row["origin"] = "Original text"
            else:
                metadata = text[max(0, loc["metadata_start"] - start) :]
                if metadata and query.casefold() in metadata.casefold():
                    row.update(origin="Record details", excerpt=metadata[:360])
        if literal:
            offset = start - loc.get("window_start", 0)
            body_end = loc.get("metadata_start", 0) - 1
            left = max(0, offset - 80)
            right = left + 360
            if start < body_end:
                right = min(right, body_end - loc.get("window_start", 0))
                row["first_character"] = start + 1
                row["last_character"] = start + len(text)
            row.update(
                excerpt=found.text[left:right],
                match=text,
                offset=offset - left,
            )
        rows.append(row)
    return rows


def _exact_results(case, actor, query, form, params, cursor):
    page = params.get("page", "1")
    page = int(page) if page.isascii() and page.isdigit() and len(page) <= 10 else 1
    page = max(1, page)
    try:
        result = exact.search(
            case,
            actor,
            query,
            **form.exact_options(),
            page=page,
            page_size=CASE_RESULT_LIMIT,
            revision=params.get("revision", ""),
            cursor=cursor,
        )
    except DatabaseError:
        return {"exact_unavailable": True}
    return {
        "exact": result,
        "exact_rows": _rows(case, result.hits, query, params, literal=True),
        "page": page,
        "pages": (result.occurrences + CASE_RESULT_LIMIT - 1) // CASE_RESULT_LIMIT,
    }


def _related_rows(case, ranked, query, params):
    rows = []
    for passage in ranked:
        members = _rows(case, passage, query, params)
        if len(members) == 1:
            rows.append(members[0])
        else:
            rows.append(
                {"messages": members, "preview": members[preview_index(passage, query)]}
            )
    return rows


def _related_results(case, actor, query, form, params):
    context = {"result_limit": CASE_RESULT_LIMIT}
    coverage = {}
    warnings = set()
    try:
        matches = passages(
            case,
            actor,
            query,
            limit=CASE_RESULT_LIMIT,
            filters=form.filters(),
            records=True,
            interactive=True,
            coverage=coverage,
            warnings=warnings,
        )
    except HostedSearchError as exc:
        context["notice"] = search_notice(exc.code)
        context["limited"] = exc.code == "search_view_budget"
    else:
        context["rows"] = _related_rows(case, matches, query, params)
        context["index"] = search_index_status(case) | coverage
        if warnings:
            context["notice"] = NOTICES[
                "search_original_missing"
                if warnings == {"search_original_missing"}
                else "search_storage_unavailable"
            ]
        else:
            context["notice"] = coverage_notice(context["index"])
    return context


@product_login_required
@require_safe
@vary_on_headers("X-Pandect-Search", "HX-Request", "X-Pandect-Restore")
def results(request, case_id):
    case = get_case(request.user, case_id)
    form = SearchForm(request.GET)
    group = request.headers.get("X-Pandect-Search", "")
    if group not in ("", "exact", "related"):
        return HttpResponseBadRequest("Unknown search group.")
    context = case_context(case, request.user)
    context.update(
        search_form=form,
        case_search_query=literal_query(request.GET.get("q", "")),
        local_only=request.GET.get("local_only") == "1",
        paging=request.headers.get("X-Pandect-Restore") == "1"
        or any(key in request.GET for key in ("page", "revision", "cursor")),
    )
    if not context["search_permitted"]:
        context["notice"] = (
            "Related search is off because the case index was deleted."
            if case.search_index_deleted
            else NOTICES[
                "search_configuration"
                if external_services_allowed(case)
                else "search_disabled"
            ]
        )
    if form.is_valid():
        context["filters_applied"] = any(
            form.cleaned_data[key] for key in SEARCH_FILTER_FIELDS
        )
        if query := form.cleaned_data["q"]:
            params = form.params(paging=True)
            related = (
                context["search_permitted"]
                and not context["local_only"]
                and not context["paging"]
                and request.method == "GET"
            )
            # A soft visit mounts two independent, cancellable result regions.
            # A normal document visit also works with scripting disabled.
            if not group and related and request.headers.get("HX-Request") == "true":
                context["loading"] = True
            else:
                if group != "related":
                    context.update(
                        _exact_results(
                            case,
                            request.user,
                            query,
                            form,
                            params,
                            request.GET.get("cursor", ""),
                        )
                    )
                if group != "exact" and related:
                    context.update(
                        _related_results(case, request.user, query, form, params)
                    )
                # Local and remote checks can outlive a grant or a policy change.
                current = get_case_for_verified_user(request.user.pk, case.pk)
                context.update(case_context(current, request.user))
                if (
                    group != "exact"
                    and related
                    and (
                        not context["search_permitted"]
                        or current.external_ai_revision != case.external_ai_revision
                    )
                ):
                    context.pop("rows", None)
                    context.pop("index", None)
                    context["notice"] = NOTICES[
                        "search_preparing"
                        if context["search_permitted"]
                        else "search_disabled"
                    ]
    template = "core/case_search/results.html"
    if group:
        template += f"#{group}"
    response = render(
        request,
        template,
        context,
        status=429 if context.get("limited") else (400 if form.errors else 200),
    )
    if context.get("limited"):
        response["Retry-After"] = "60"
    return response


@product_login_required
@require_safe
def suggestions(request, case_id):
    case = get_case(request.user, case_id)
    form = SearchForm(request.GET)
    rows = []
    if form.is_valid() and len(query := form.cleaned_data["q"]) >= 2:
        try:
            matches = exact.iter_hits(
                case, request.user, query, bounded=True, **form.exact_options()
            )
            rows = _rows(case, islice(matches, 6), query, form.params(), literal=True)
        except DatabaseError:
            return JsonResponse({"results": []}, status=503)
        get_case(request.user, case_id)
    return JsonResponse(
        {
            "results": [
                {
                    "title": row["title"],
                    "label": f"{row['label']} · {row['origin']}",
                    "url": row["url"],
                }
                for row in rows
            ]
        }
    )


@product_login_required
@require_POST
def nudge(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    try:
        token = UUID(request.POST.get("token", ""))
    except ValueError:
        return HttpResponseBadRequest("Invalid indexing delivery.")
    try:
        queued = nudge_case_search(case, request.user, token)
    except HostedSearchError as exc:
        messages.error(request, search_notice(exc.code))
    else:
        messages.info(
            request,
            "Search indexing queued from its last saved position."
            if queued
            else "No interrupted indexing work was found.",
        )
    return redirect("core:analysis:processing", case_id=case.pk)


@product_login_required
@require_POST
def recheck(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    try:
        index_id = UUID(request.POST.get("index", ""))
    except ValueError:
        return HttpResponseBadRequest("Invalid search index.")
    try:
        queued = recheck_case_search(case, request.user, index_id)
    except HostedSearchError as exc:
        messages.error(request, search_notice(exc.code))
    else:
        messages.info(
            request,
            "Full search index recheck queued."
            if queued
            else "No new recheck was queued. See the current indexing status.",
        )
    return redirect(
        reverse(
            "core:analysis:processing", args=[case.pk], fragment="case-search-index"
        )
    )


@product_login_required
@require_POST
def retry(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    try:
        queued = resume_case_search(case, request.user)
    except HostedSearchError as exc:
        messages.error(request, search_notice(exc.code))
    else:
        messages.info(
            request,
            "Search indexing queued."
            if queued
            else INDEX_LABELS[search_index_state(case)[1]],
        )
    return redirect(
        reverse(
            "core:analysis:processing", args=[case.pk], fragment="case-search-index"
        )
    )
