"""Exact candidate strings in retained analysis, never inferred identities."""

import re

from django import forms
from django.contrib import messages
from django.contrib.postgres.aggregates import BoolOr
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import CharField, Count, F, OuterRef, Q, Subquery, Value, Window
from django.db.models.functions import Cast, Coalesce, Concat, RowNumber, Substr
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST, require_safe

from cases.permissions import case_context, get_case, require_verified_email
from config.access import product_login_required
from core.analysis.catalogue import (
    FindingScopeForm,
    finding_rows,
    identifier_queryset,
    marked_finding,
    raw_finding_item,
)
from core.analysis.errors import AnalysisError
from core.analysis.identifier_links import RULES, add_links, review_history, save_review
from core.analysis.navigation import add_finding_returns
from core.analysis.published import EARLIER_IDENTIFIER_CANDIDATES
from core.models import AnalysisFinding, AnalysisFindingSource, AnalysisReview

IDENTIFIERS = {
    "email": "Email",
    "phone": "Phone candidate",
    "url": "URL",
    "domain": "Domain candidate",
    "identifier": "Identifier candidate",
    "plate": "Plate-text candidate",
}


class IdentifierForm(FindingScopeForm):
    q = forms.CharField(
        label="Find an identifier",
        required=False,
        max_length=200,
        widget=forms.SearchInput(attrs={"placeholder": "Find an identifier"}),
    )
    identifier_type = forms.ChoiceField(
        label="Identifier type",
        required=False,
        choices=[("", "All identifier types"), *IDENTIFIERS.items()],
    )
    field_order = ("q", "identifier_type", "kind", "person", "history", "evidence")


def _occurrences(case, queryset):
    return queryset.annotate(
        run_id=F("result__run_id"),
        # Keep both columns when Django masks the window query's ordering fields.
        excerpt=Substr("preview", 1, 300),
        important=marked_finding(case),
        raw_item=raw_finding_item(),
    ).only(
        "id",
        "case_id",
        "result_id",
        "item_index",
        "label",
        "weak",
        "preview",
        "match_kind",
        "match_key",
        "match_digest",
        "match_version",
    )


def _latest_occurrences(case, matching):
    """Keep the newest occurrence per original, including across overlapping runs."""
    # Apply citation eligibility once before picking the first match per source.
    return (
        matching.filter(sources__case=case)
        .annotate(
            position=Window(
                RowNumber(),
                partition_by=[
                    "sources__kind",
                    "sources__evidence_id",
                    "sources__attachment_id",
                ],
                order_by=["-result__run__created_at", "-result__run_id", "item_index"],
            )
        )
        .filter(position=1)
        .distinct()
    )


def _page_rows(case, queryset, request, group):
    page = Paginator(_occurrences(case, queryset), 25).get_page(request.GET.get("page"))
    findings = list(page.object_list)
    page.object_list = finding_rows(case, findings, navigation={}, comparison=True)
    add_links(case, group, findings, page.object_list, request.user)
    for row in page.object_list:
        row["link_origin"] = f"{request.get_full_path()}#finding-{row['id']}"
    add_finding_returns(
        page.object_list,
        request.get_full_path(),
        case.pk,
        detail_label="Back to comparison",
    )
    return page


@product_login_required
@require_POST
@transaction.atomic
def review(request, case_id, finding_id):
    case = get_case(request.user, case_id, edit=True, lock=True)
    require_verified_email(request.user)
    kind = request.GET.get("identifier")
    decision = request.POST.get("decision")
    if kind not in RULES or decision not in AnalysisReview.Decision.values:
        raise Http404("Link unavailable.")
    matching = identifier_queryset(case, {}).filter(
        match_kind=kind,
        match_digest=request.GET.get("key", ""),
        result__run__operation="entities",
    )
    # Apply the requested ID after ranking so a stale occurrence cannot win.
    current = _latest_occurrences(case, matching).values("pk")
    eligible = AnalysisFinding.objects.filter(case=case, pk__in=current)
    finding = get_object_or_404(_occurrences(case, eligible), pk=finding_id)
    group = {
        "match_kind": kind,
        "match_digest": finding.match_digest,
        "match_version": finding.match_version,
    }
    comparison = finding_rows(case, [finding], navigation={}, comparison=True)
    add_links(case, group, [finding], comparison, request.user)
    row = comparison[0]
    selected = row.get("identifier_input")
    if (
        not selected
        or not AnalysisFindingSource.objects.filter(
            case=case, finding__in=matching.filter(match_version=finding.match_version)
        )
        .exclude(
            kind=selected["kind"],
            evidence_id=selected["evidence_id"],
            attachment_id=selected.get("attachment_id"),
        )
        .exists()
    ):
        raise Http404("Link unavailable.")
    try:
        saved = save_review(
            case,
            request.user,
            row,
            finding,
            group,
            request.POST.get("revision"),
            decision,
        )
    except AnalysisError, forms.ValidationError:
        saved = False
    if saved:
        messages.success(request, "Identifier link review saved.")
    else:
        messages.warning(
            request,
            "The match or a review changed. "
            "Check the latest records and decisions before trying again.",
        )
    return redirect(
        reverse(
            "core:analysis:connections",
            args=[case.pk],
            query=request.GET,
            fragment=f"finding-{finding.pk}",
        )
    )


@product_login_required
@require_safe
def connections(request, case_id):
    case = get_case(request.user, case_id)
    form = IdentifierForm(request.GET, case=case)
    valid = form.is_valid()
    filters = form.cleaned_data if valid else {}
    findings = identifier_queryset(case, filters)
    if filters.get("identifier_type"):
        findings = findings.filter(match_kind=filters["identifier_type"])
    if not valid:
        findings = findings.none()
    # Count exact original/attachment identities, not extraction versions or runs.
    identity = Concat(
        F("sources__kind"),
        Value(":"),
        Cast("sources__evidence_id", CharField()),
        Value(":"),
        Coalesce(Cast("sources__attachment_id", CharField()), Value("")),
    )
    sample = findings.filter(
        match_kind=OuterRef("match_kind"),
        match_digest=OuterRef("match_digest"),
        match_version=OuterRef("match_version"),
    ).values("pk")[:1]
    groups = (
        findings.filter(sources__case=case)
        .order_by()
        .values(
            "match_kind",
            "match_digest",
            "match_version",
        )
        .annotate(
            original_count=Count(identity, distinct=True),
            checksum_count=Count("sources__source_sha256", distinct=True),
            earlier_rules=BoolOr(EARLIER_IDENTIFIER_CANDIDATES),
            partial_count=Count(
                "pk", filter=Q(result__run__status="partial"), distinct=True
            ),
            sample_id=Subquery(sample),
        )
        .filter(original_count__gte=2)
        .order_by("-original_count", "match_kind", "match_digest")
    )
    context = case_context(case, request.user) | {
        "nav_section": "connections",
        "form": form,
        "filters": filters,
    }
    digest = request.GET.get("key", "")
    kind = request.GET.get("identifier", "")
    query = {
        key: value for key, value in request.GET.items() if key in form.fields and value
    }
    if digest:
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or kind not in IDENTIFIERS:
            raise Http404("Connection not found.")
        group = groups.filter(match_kind=kind, match_digest=digest).first()
        if group is None:
            raise Http404("Connection not found.")
        matching = findings.filter(
            match_kind=kind, match_digest=digest, match_version=group["match_version"]
        )
        page = _page_rows(case, _latest_occurrences(case, matching), request, group)
        if kind in RULES:
            context["review_history"] = review_history(
                case, group, request, page.object_list
            )
        list_page = request.GET.get("list_page", "")
        if re.fullmatch(r"[1-9][0-9]{0,8}", list_page):
            query["page"] = list_page
        context |= {
            "back_url": reverse(
                "core:analysis:connections",
                args=[case.pk],
                query=query,
                fragment=f"identifier-{kind}-{digest}",
            ),
            "page_obj": page,
            "rows": page.object_list,
            "connection": group,
            "identifier_label": IDENTIFIERS[kind],
        }
    else:
        page = Paginator(groups, 25).get_page(request.GET.get("page"))
        retained = list(page.object_list)
        samples = (
            findings.filter(pk__in=[group["sample_id"] for group in retained])
            .annotate(
                run_id=F("result__run_id"),
                excerpt=Substr("match_key", 1, 300),
            )
            .only(
                "id", "case_id", "result_id", "item_index", "label", "weak", "preview"
            )
        )
        checked = {row["id"]: row for row in finding_rows(case, samples)}
        if page.number > 1:
            query["list_page"] = page.number
        for group in retained:
            row = checked[group["sample_id"]]
            group |= {
                "label": IDENTIFIERS[group["match_kind"]],
                "value": row["excerpt"],
                "unavailable": row["unavailable"],
                "duplicate_checksums": group["checksum_count"]
                < group["original_count"],
                "url": reverse(
                    "core:analysis:connections",
                    args=[case.pk],
                    query=query
                    | {
                        "key": group["match_digest"],
                        "identifier": group["match_kind"],
                    },
                ),
            }
        page.object_list = retained
        context |= {"page_obj": page, "groups": retained}
    response = render(request, "core/analysis/connections.html", context)
    response["Cache-Control"] = "private, no-store"
    return response
