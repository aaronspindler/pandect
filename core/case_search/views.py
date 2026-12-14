"""Investigator-facing passage search and private index recovery."""

from datetime import date, datetime, time, timedelta
from time import monotonic
from uuid import UUID

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe

from cases.external import external_services_allowed
from cases.permissions import (
    case_context,
    get_case,
    get_case_for_verified_user,
    searchable_cases,
)
from config.access import product_login_required
from core.evidence.citation_navigation import citation_link

from .cloudflare import HostedSearchError, check_deadline
from .hosted import hits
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
CROSS_CASE_RESULT_LIMIT = 4
CROSS_CASE_SEARCH_SECONDS = 8
CROSS_CASE_TIMEOUT_NOTICE = "Search time ran out. Open this case to search it directly."


class SearchForm(forms.Form):
    q = forms.CharField(
        max_length=200,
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["form"] = "case-search"

    def clean(self):
        values = super().clean()
        if (
            values.get("start")
            and values.get("end")
            and values["start"] > values["end"]
        ):
            self.add_error("end", "Choose an end date on or after the start date.")
        return values

    def filters(self):
        start, end = self.cleaned_data["start"], self.cleaned_data["end"]
        return {
            "record_type": self.cleaned_data["type"],
            "start": timezone.make_aware(datetime.combine(start, time.min))
            if start
            else None,
            "end": timezone.make_aware(
                datetime.combine(end + timedelta(days=1), time.min)
            )
            if end and end < date.max
            else None,
        }


def result_rows(
    case, actor, query, limit, filters=None, *, deadline=None, warnings=None
):
    rows = []
    timing = {"deadline": deadline} if deadline is not None else {}
    for found, start, text in hits(
        case,
        actor,
        query,
        limit=limit,
        filters=filters,
        records=True,
        interactive=True,
        warnings=warnings,
        **timing,
    ):
        url = found.url
        loc = found.locator
        label = kind_label(loc)
        if loc["surface"] == "original" and loc["kind"] == "text":
            # Indexed text has a newline between the original and its metadata.
            # A mixed chunk can identify an original passage when the investigator's
            # phrase is present within the verified body portion.
            original = text[: max(0, loc["metadata_start"] - 1 - start)]
            if original and (
                len(original) == len(text) or query.casefold() in original.casefold()
            ):
                label, text = "Original text", original
                url = reverse(
                    "core:evidence:detail",
                    args=(case.pk, "text", loc["pk"]),
                    query={"passage": f"{start}-{start + len(original)}"},
                    fragment="cited-passage",
                )
            elif query.casefold() in text[len(original) :].casefold():
                label, text = "Record details", text[len(original) :].strip()
        rows.append(
            {
                "title": loc["label"],
                "url": url,
                "label": label,
                "excerpt": text[:360],
            }
        )
    return rows


def _with_case_search_return(case, rows, query):
    origin = reverse("core:search:results", args=[case.pk], query=query)
    for row in rows:
        row["url"] = citation_link(row["url"], origin, case.pk, "Back to case search")
    return rows


@product_login_required
@require_safe
def results(request, case_id):
    case = get_case(request.user, case_id)
    form = SearchForm(request.GET)
    context = case_context(case, request.user) | {
        "search_form": form,
        "case_search_query": request.GET.get("q", "").strip(),
        "result_limit": CASE_RESULT_LIMIT,
    }
    if not context["search_permitted"]:
        context["notice"] = NOTICES[
            "search_disabled"
            if not external_services_allowed(case)
            else "search_configuration"
        ]
        return render(request, "core/case_search/results.html", context)
    valid = form.is_valid()
    limited = False
    warnings = set()
    if valid:
        context["filters_applied"] = any(
            form.cleaned_data[key] for key in SEARCH_FILTER_FIELDS
        )
    if valid and (query := form.cleaned_data["q"]):
        try:
            rows = result_rows(
                case,
                request.user,
                query,
                CASE_RESULT_LIMIT,
                form.filters(),
                warnings=warnings,
            )
            params = {
                key: form.cleaned_data[key]
                for key in SEARCH_FILTER_FIELDS
                if form.cleaned_data[key]
            }
            context["rows"] = _with_case_search_return(
                case, rows, {"q": query, **params}
            )
        except HostedSearchError as exc:
            context["notice"] = search_notice(exc.code)
            limited = exc.code == "search_view_budget"
    incomplete = bool(warnings)
    if incomplete:
        context["notice"] = NOTICES[
            "search_original_missing"
            if warnings == {"search_original_missing"}
            else "search_storage_unavailable"
        ]
    elif "rows" in context:
        index = search_index_status(case, count_passages=False)
        context["notice"] = coverage_notice(index)
        incomplete = index.get("coverage_incomplete") or index["reason"]
    if incomplete and not context.get("rows"):
        context.pop("rows", None)
    # The query or coverage check may have outlived the grant that authorized it.
    current = get_case_for_verified_user(request.user.pk, case.pk)
    context.update(case_context(current, request.user))
    if (
        not context["search_permitted"]
        or current.external_ai_revision != case.external_ai_revision
    ):
        context.pop("rows", None)
        context["notice"] = NOTICES[
            "search_preparing" if context["search_permitted"] else "search_disabled"
        ]
    response = render(
        request,
        "core/case_search/results.html",
        context,
        status=429 if limited else (400 if form.errors else 200),
    )
    if limited:
        response["Retry-After"] = "60"
    return response


@product_login_required
@require_safe
def suggestions(request, case_id):
    case = get_case(request.user, case_id)
    query = request.GET.get("q", "").strip()
    results = []
    if 2 <= len(query) <= 200:
        try:
            results = _with_case_search_return(
                case, result_rows(case, request.user, query, 6), {"q": query}
            )
        except HostedSearchError as exc:
            if exc.code == "search_view_budget":
                return JsonResponse(
                    {"results": []}, status=429, headers={"Retry-After": "60"}
                )
            return JsonResponse({"results": []}, status=503)
    return JsonResponse(
        {"results": [{k: r[k] for k in ("title", "label", "url")} for r in results]}
    )


@product_login_required
@require_safe
def all_cases(request):
    query = request.GET.get("q", "").strip()
    if len(query) > 200:
        return render(
            request,
            "core/case_search/all_cases.html",
            {"error": "Use 200 characters or fewer."},
            status=400,
        )
    groups = []
    limited = False
    enabled = searchable_cases(request.user).order_by("name", "pk")
    page = Paginator(enabled, 8).get_page(request.GET.get("page"))
    if query:
        deadline = monotonic() + CROSS_CASE_SEARCH_SECONDS
        for case in page:
            try:
                check_deadline(deadline)
                rows = result_rows(
                    case,
                    request.user,
                    query,
                    CROSS_CASE_RESULT_LIMIT,
                    deadline=deadline,
                )
                groups.append({"case": case, "rows": rows})
            except Http404, PermissionDenied:
                continue
            except HostedSearchError as exc:
                limited |= exc.code == "search_view_budget"
                groups.append(
                    {
                        "case": case,
                        "notice": CROSS_CASE_TIMEOUT_NOTICE
                        if exc.code == "search_deadline"
                        else search_notice(exc.code),
                    }
                )
        # Membership might have changed during another case's request.
        current = set(
            searchable_cases(request.user)
            .filter(pk__in=[group["case"].pk for group in groups])
            .values_list("pk", "external_ai_revision")
        )
        groups = [
            g
            for g in groups
            if (g["case"].pk, g["case"].external_ai_revision) in current
        ]
    response = render(
        request,
        "core/case_search/all_cases.html",
        {
            "groups": groups,
            "query": query,
            "page": page,
            "result_limit": CROSS_CASE_RESULT_LIMIT,
        },
        status=429 if limited else 200,
    )
    if limited:
        response["Retry-After"] = "60"
    return response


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
