from uuid import UUID

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST, require_safe

from cases.permissions import case_context, get_case, require_verified_email
from config.access import product_login_required
from core.analysis.navigation import finding_url
from core.evidence.citation_navigation import citation_link, citation_navigation_context
from core.models import AnalysisReview
from core.relationships import open_edge, reviewed_edges


@product_login_required
@require_safe
def index(request, case_id):
    case = get_case(request.user, case_id)
    edges = (
        reviewed_edges(case).select_related("result").order_by("-available_at", "pk")
    )
    navigation = citation_navigation_context(request)
    lead = request.GET.get("lead")
    if lead is not None:
        try:
            edges = edges.filter(pk=UUID(lead))
        except ValueError:
            raise Http404 from None
    page = Paginator(edges, 25).get_page(request.GET.get("page"))
    if lead is not None and not page:
        raise Http404
    reviews = (
        AnalysisReview.objects.filter(case=case)
        .select_related("reviewed_by__historical_attribution")
        .in_bulk([edge.review_id for edge in page if edge.review_id])
    )
    for edge in page:
        edge.current_review = reviews.get(edge.review_id)
        material = open_edge(case, edge, None)
        if material:
            origin = (
                request.get_full_path()
                if lead
                else f"{request.path}?page={page.number}"
            ) + f"#relationship-{edge.pk}"
            edge.source_url = citation_link(
                material.url, origin, case.pk, "Back to relationships"
            )
            edge.finding_url = citation_link(
                finding_url(case.pk, edge.result.run_id, edge.item_index),
                origin,
                case.pk,
                "Back to relationships",
            )
    return render(
        request,
        "core/analysis/relationships.html",
        case_context(case, request.user)
        | navigation
        | {"page_obj": page, "nav_section": "connections", "focused": bool(lead)},
    )


@product_login_required
@require_POST
@transaction.atomic
def review(request, case_id, edge_id):
    case = get_case(request.user, case_id, edit=True, lock=True)
    require_verified_email(request.user)
    edge = get_object_or_404(reviewed_edges(case), pk=edge_id)
    decision = request.POST.get("decision")
    if decision not in AnalysisReview.Decision.values or not open_edge(
        case, edge, None
    ):
        raise Http404("Relationship unavailable.")
    if request.POST.get("review_id", "") != str(edge.review_id or ""):
        messages.warning(
            request,
            "The review changed. Check the latest decision and try again.",
        )
    elif decision != edge.decision:
        AnalysisReview.objects.create(
            case=case,
            result=edge.result,
            item_index=edge.item_index,
            reviewed_by=request.user,
            decision=decision,
        )
    navigation = citation_navigation_context(
        request, reader_path=reverse("core:analysis:relationships", args=[case.pk])
    )
    if navigation:
        return redirect(navigation["citation_reader_url"])
    page = request.POST.get("page", "")
    return redirect(
        reverse(
            "core:analysis:relationships",
            args=(case.pk,),
            query={"page": page}
            if len(page) <= 9 and page.isascii() and page.isdecimal()
            else None,
            fragment=f"relationship-{edge.pk}",
        )
    )
