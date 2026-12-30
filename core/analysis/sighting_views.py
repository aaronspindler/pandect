"""Private case pages for composing and reviewing sighting groups."""

from functools import partial
from urllib.parse import urlencode
from uuid import UUID, uuid4

from django import forms
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Exists, F, OuterRef, Value
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)
from django.views.decorators.vary import vary_on_headers

from cases.permissions import case_context, get_case, get_case_for_verified_user
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.analysis.important import has_available_citations
from core.analysis.navigation import (
    citation_context_links,
    evidence_return_label,
    evidence_return_url,
    finding_url,
    findings_list_query,
    retained_finding_url,
)
from core.analysis.sightings import (
    ANCHOR_KINDS,
    MAX_CANDIDATES,
    MAX_SELECTION,
    REVIEW_DECISIONS,
    candidate_links,
    review_outcome,
    review_sighting,
    saved_group,
    sighting_reviews,
    sighting_runs,
    start_sighting,
    validate_current_sighting,
)
from core.analysis.source_resolution import SourceResolutionCache, require_active_images
from core.case_search.discovery import discover, literal_query, related_sources
from core.case_search.sources import name, vehicle_name
from core.evidence.citation_navigation import citation_link, citation_navigation_context
from core.evidence.collection import evidence_page
from core.evidence.queries import scoped_evidence
from core.evidence.types import KIND_LABELS, LOCATION_KINDS
from core.important.navigation import return_params
from core.important.reader import reader_context
from core.models import AnalysisFindingSource, AnalysisRun
from image.comparisons import plate_pair


class SightingForm(forms.Form):
    anchor = forms.CharField(max_length=80, widget=forms.HiddenInput)
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    links = forms.Field(
        label="Direct connections",
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def clean_links(self):
        links = self.cleaned_data["links"]
        if len(links) > MAX_SELECTION or any(len(link) > 160 for link in links):
            raise ValidationError("Choose a smaller selection of direct connections.")
        return links


class ReviewForm(forms.Form):
    revision = forms.UUIDField(required=False)
    decision = forms.ChoiceField(choices=REVIEW_DECISIONS)


def _picker_sources(case, kind):
    """Keep list and selection labels on the same scoped, bounded query."""
    subject = Value("")
    if kind == "person-location":
        subject = name("person__")
    elif kind == "vehicle-location":
        subject = vehicle_name("vehicle__")
    return (
        scoped_evidence(case, kind)
        .filter(is_archived=False)
        .order_by()
        .values(
            "id",
            "title",
            "created_at",
            kind=Value(kind),
            subject=subject,
            timestamp=F("observed_at" if kind in LOCATION_KINDS else "collected_at"),
        )
    )


def _source_choice(case, token, kinds):
    kind, _, raw_id = token.partition(":")
    if kind not in kinds:
        raise Http404("Observation not found.")
    try:
        source_id = UUID(raw_id)
    except ValueError:
        raise Http404("Observation not found.") from None
    return _picker_row(get_object_or_404(_picker_sources(case, kind), pk=source_id))


def _evidence_page(case, kinds, query, page, results):
    sources = {}
    for kind in kinds:
        queryset = _picker_sources(case, kind)
        if query and not results.notice and results.index is None:
            queryset = queryset.filter(pk__in=results.evidence[kind])
        sources[kind] = queryset
    return evidence_page(sources, page, results)


def _search_sources(case, actor, kinds, query, page, *, submit=False):
    matches = discover(case, actor, query)
    exact = _evidence_page(case, kinds, query, page, matches)
    if not matches.notice:
        matches.load_excerpts(
            case, actor, query, (f"{row['kind']}:{row['id']}" for row in exact)
        )
        for row in exact:
            row["match"] = matches.excerpts.get((row["kind"], str(row["id"])))
    related = related_sources(case, actor, query) if submit else None
    additional = []
    if related and related.evidence:
        current = {(row["kind"], row["id"]) for row in exact}
        for row in _evidence_page(case, kinds, query, 1, related):
            if (row["kind"], row["id"]) not in current:
                row["related"] = True
                row["match"] = related.excerpts.get((row["kind"], str(row["id"])))
                additional.append(row)
    return exact, additional, related, matches.notice


def _picker_row(source):
    kind = source["kind"]
    return source | {
        "token": f"{kind}:{source['id']}",
        "label": KIND_LABELS[kind],
        "time_label": "Observed" if kind in LOCATION_KINDS else "Collected",
    }


def _context_selection(data):
    selected = {
        key.removeprefix("context_"): role
        for key, role in data.items()
        if key.startswith("context_") and role in {"supporting", "contrary"}
    }
    if any(len(token) > 80 for token in selected) or any(
        list(selected.values()).count(role) > MAX_SELECTION
        for role in ("supporting", "contrary")
    ):
        raise ValidationError(f"Select up to {MAX_SELECTION} records in each role.")
    return selected


def _context_rows(case, page, selected):
    page_rows = [_picker_row(source) for source in page]
    rows = {row["token"]: row for row in page_rows}
    for token in sorted(selected.keys() - rows.keys()):
        try:
            rows[token] = _source_choice(case, token, KIND_LABELS)
        except Http404:
            # Keep the user's draft visible without exposing an unavailable source.
            rows[token] = {
                "token": token,
                "title": "Unavailable record",
                "label": "Clear this selection before saving",
            }
    return [row | {"role": selected.get(token, "")} for token, row in rows.items()]


def _original_url(case, kind, evidence_id):
    return reverse("core:evidence:detail", args=(case.pk, kind, evidence_id))


def _endpoint(case, source, *, context_links=None, origin="", observations=None):
    back = partial(
        citation_link, origin=origin, case_id=case.pk, label="Back to sighting group"
    )
    finding = source.get("finding")
    link = (context_links or {}).get(source["source_id"])
    timestamp = (observations or {}).get(source["source_id"])
    if source.get("observed_at"):
        timestamp = parse_datetime(source["observed_at"])
    return source | {
        "original_url": back(
            _original_url(case, source["kind"], source["evidence_id"])
        ),
        "context_link": (back(link[0]), link[1]) if link else None,
        "finding_url": back(
            finding_url(case.pk, finding["run_id"], finding["item_index"])
        )
        if finding
        else "",
        "location": source["kind"] in LOCATION_KINDS,
        "timestamp": timestamp,
    }


def _display_links(links, endpoint, selected=()):
    return [
        link
        | {
            "endpoints": [endpoint(source) for source in link["endpoints"]],
            "selected": link.get("token") in selected,
        }
        for link in links
    ]


@product_login_required
@require_safe
def index(request, case_id):
    case = get_case(request.user, case_id)
    page = Paginator(sighting_runs(case).select_related("result"), 25).get_page(
        request.GET.get("page")
    )
    rows = _group_rows(case, page)
    return render(
        request,
        "core/analysis/sighting_groups.html",
        case_context(case, request.user) | {"page": page, "rows": rows},
    )


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@vary_on_headers("X-Pandect-Restore")
def create(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    data = request.POST if request.method == "POST" else request.GET
    anchor_token = data.get("anchor", "")
    context = case_context(case, request.user)
    context["local_only"] = data.get("local_only") == "1"
    if not anchor_token:
        if request.method == "POST":
            raise Http404("Observation not found.")
        query = literal_query(data.get("q", ""))
        page, extra, related, notice = _search_sources(
            case,
            request.user,
            ANCHOR_KINDS,
            query,
            data.get("page"),
            submit=request.method == "GET"
            and request.headers.get("X-Pandect-Restore") != "1"
            and "find" in data
            and "page" not in data
            and not context["local_only"],
        )
        context.update(additional=extra, related=related, search_notice=notice)
        return render(
            request,
            "core/analysis/sighting_choose.html",
            context
            | {
                "page": page,
                "observations": map(_picker_row, [*page, *extra]),
                "q": query,
            },
        )
    anchor = _source_choice(case, anchor_token, ANCHOR_KINDS)
    is_post = request.method == "POST"
    form = SightingForm(
        request.POST if is_post else None, initial={"anchor": anchor_token}
    )
    selected = {}
    browse_context = data.get("browse_context") if is_post else None
    if is_post:
        try:
            selected = _context_selection(data)
            if form.is_valid() and browse_context is None:
                run = start_sighting(
                    request.user,
                    case.pk,
                    anchor_token,
                    form.cleaned_data["links"],
                    selected,
                    submission_id=form.cleaned_data["submission_id"],
                )
                return redirect("core:analysis:sighting_detail", case.pk, run.pk)
        except ValidationError as error:
            form.add_error(None, error)
        except AnalysisError, Http404:
            form.add_error(
                None,
                "A selection is unavailable. Choose an active record or comparison.",
            )
    try:
        candidates = candidate_links(case, anchor_token)
    except ValidationError, AnalysisError, Http404:
        candidates = []
    query = (
        literal_query(data.get("context_query", ""))
        if is_post and browse_context != "clear"
        else ""
    )
    page, extra, related, notice = _search_sources(
        case,
        request.user,
        tuple(KIND_LABELS),
        query,
        browse_context,
        submit=browse_context == "search" and not context["local_only"],
    )
    context.update(additional=extra, related=related, search_notice=notice)
    return render(
        request,
        "core/analysis/sighting_create.html",
        context
        | {
            "anchor": anchor,
            "anchor_url": _original_url(case, anchor["kind"], anchor["id"]),
            "anchor_list_url": reverse(
                "core:analysis:sighting_create",
                args=[case.pk],
                query={
                    key: request.GET[key]
                    for key in ("q", "page", "local_only")
                    if key in request.GET
                },
            ),
            "form": form,
            "links": _display_links(
                candidates, partial(_endpoint, case), form["links"].value() or ()
            ),
            "context_page": page,
            "context_records": _context_rows(case, [*page, *extra], selected),
            "context_open": bool(browse_context or selected),
            "context_query": query,
            "candidate_limit": MAX_CANDIDATES,
            "selection_limit": MAX_SELECTION,
        },
        status=400 if form.errors else 200,
    )


def _group_rows(case, runs, *, hide_unavailable=False):
    cache = SourceResolutionCache(case, with_content=False, active_only=True)
    rows = []
    for run in runs:
        result = getattr(run, "result", None)
        title, status = "Sighting group", run.get_status_display()
        description = ""
        if result is not None or run.status == AnalysisRun.Status.COMPLETE:
            try:
                _, values, _ = saved_group(case, run, cache=cache)
            except AnalysisError:
                if hide_unavailable:
                    continue
                status = "Proposal unavailable"
            else:
                title = values["anchor"]["title"]
                description = values["links"][0]["endpoints"][1]["title"]
                if remaining := len(values["links"]) - 1:
                    description += f" and {remaining} more"
                status = "Saved proposal"
        rows.append(
            {"run": run, "title": title, "description": description, "status": status}
        )
    return rows


def _alternative_page(case, run, values, number):
    endpoint_ids = {
        endpoint["evidence_id"]
        for link in values["links"]
        for endpoint in link["endpoints"]
    }
    original_matches = AnalysisFindingSource.objects.filter(
        case=case,
        finding__case=case,
        finding__result_id=OuterRef("result__pk"),
        evidence_id__in=endpoint_ids,
    )
    alternatives = (
        sighting_runs(case)
        .exclude(equivalence_key=run.equivalence_key)
        .filter(
            Exists(original_matches),
            result__case=case,
            result__data__items__0__values__member_identities__has_any_keys=values[
                "member_identities"
            ],
        )
        .select_related("result")
    )
    page = Paginator(alternatives, 25).get_page(number)
    page.object_list = _group_rows(case, page, hide_unavailable=True)
    return page


def _navigation(request, case, run):
    reader_path = retained_finding_url(case.pk, run, 0)
    context = citation_navigation_context(request, reader_path=reader_path)
    params = return_params(request.GET)
    if context:
        params["source_return"] = request.GET["source_return"]
    elif reader_url := evidence_return_url(case.pk, request.GET):
        params["return_evidence"] = request.GET["return_evidence"]
        context["citation_back_url"] = reader_url
        context["citation_back_label"] = evidence_return_label(reader_url)
    elif (findings_back := findings_list_query(request.GET)) is not None:
        params["return_findings"] = urlencode(findings_back)
        context["findings_back_url"] = reverse(
            "core:analysis:browse", args=[case.pk], query=findings_back
        )
        context["nav_section"] = "analysis"
    context["sighting_path"] = reader_path
    context["sighting_url"] = retained_finding_url(case.pk, run, 0, history=params)
    context["review_url"] = reverse(
        "core:analysis:sighting_review", args=[case.pk, run.pk], query=params
    )
    return context


def _detail(request, case, run, *, issue="", status=200):
    context = {"run": run, "issue": issue}
    context.update(_navigation(request, case, run))
    if not hasattr(run, "result") and run.status != AnalysisRun.Status.COMPLETE:
        return redirect("core:analysis:detail", case.pk, run.pk)
    try:
        result, values, sources = saved_group(
            case,
            run,
            cache=SourceResolutionCache(case, with_content=False, active_only=True),
        )
        context |= _saved_detail(
            request, case, run, result, values, sources, context["sighting_url"]
        )
    except AnalysisError:
        context["unavailable"] = True
    else:
        source_map = {str(source.id): source for source in sources}
        if has_available_citations(run.operation, result.data["items"][0], source_map):
            context.update(
                reader_context(
                    request,
                    case,
                    finding_result=result,
                    item_index=0,
                    source_url=context["sighting_url"],
                )
            )
    current = get_case_for_verified_user(request.user.pk, case.pk)
    context.update(case_context(current, request.user))
    return render(request, "core/analysis/sighting_detail.html", context, status=status)


def _saved_detail(request, case, run, result, values, sources, origin):
    # Other proposals may need slow storage checks. Choose the current
    # decision and any outlines only after those checks finish.
    alternatives = _alternative_page(case, run, values, request.GET.get("alternatives"))
    if alternatives.paginator.count:
        require_active_images(case, sources)
    stale_code = ""
    try:
        validate_current_sighting(run, case, sources)
    except AnalysisError as error:
        stale_code = error.code
    reviews = sighting_reviews(case, result).select_related("reviewed_by")
    latest = reviews.first()
    history = Paginator(reviews, 25).get_page(
        1 if request.method == "POST" else request.GET.get("reviews")
    )
    # Direct associations retain source IDs. Read their observation times
    # from the verified originals without changing the saved proposal.
    endpoint = partial(
        _endpoint,
        case,
        origin=origin,
        context_links=citation_context_links(case, sources),
        observations={
            str(source.id): source.item.observed_at
            for source in sources
            if source.kind in LOCATION_KINDS
        },
    )
    links = _display_links(values["links"], endpoint)
    if (
        not stale_code
        and latest
        and latest.decision == "accepted"
        and len(sources) == 2
        and all(s.kind == "image" for s in sources)
        and not result.findings.filter(hidden_from_catalogue=True).exists()
    ):
        if regions := plate_pair(case, links):
            for member, region in zip(links[0]["endpoints"], regions, strict=True):
                member["preview"] = region
    return {
        "result": result,
        "stale_code": stale_code,
        "anchor": endpoint(values["anchor"]),
        "links": links,
        "supporting": [endpoint(source) for source in values["supporting"]],
        "contrary": [endpoint(source) for source in values["contrary"]],
        "alternatives": alternatives,
        "revision": latest.pk if latest else "",
        "outcome": review_outcome(latest),
        "history": history,
        "history_rows": [(entry, review_outcome(entry)) for entry in history],
        "retry_id": uuid4(),
    }


@product_login_required
@require_safe
def detail(request, case_id, run_id):
    case = get_case(request.user, case_id)
    return _detail(request, case, get_object_or_404(sighting_runs(case), pk=run_id))


@product_login_required
@require_POST
def review(request, case_id, run_id):
    form = ReviewForm(request.POST)
    case, run, issue_code = review_sighting(
        request.user, case_id, run_id, **(form.cleaned_data if form.is_valid() else {})
    )
    if not issue_code:
        return redirect(_navigation(request, case, run)["sighting_url"])
    issue, status = {
        "invalid_decision": ("Choose a valid review decision.", 400),
        "review_changed": (
            "The review changed. Your decision wasn’t saved.",
            409,
        ),
        "source_changed": (
            "A source is no longer current. Review the retained history.",
            409,
        ),
    }[issue_code]
    return _detail(request, case, run, issue=issue, status=status)
