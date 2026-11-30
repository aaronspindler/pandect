"""Inspect and acknowledge a case's retained trip address comparison."""

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.navigation import finding_url
from geo.address_assessments import (
    active_assessment_sources,
    current_address_assessments,
)
from geo.assessment_models import TripAddressAssessment
from geo.trip_processing import observation_trip_urls

REVIEW_OUTCOMES = ("flagged", "unmapped")


@product_login_required
@require_safe
def detail(request, case_id, assessment_id):
    case = get_case(request.user, case_id)
    assessment = get_object_or_404(
        TripAddressAssessment.objects.select_related("lookup", "reviewed_by"),
        pk=assessment_id,
        case=case,
        lookup__case=case,
        lookup__run__case=case,
    )
    sources = (
        active_assessment_sources(case)
        .filter(assessment=assessment)
        .select_related("observation")
        .order_by("observation__observed_at", "observation_id")
    )
    source_page = Paginator(sources, 25).get_page(request.GET.get("page"))
    if not source_page.paginator.count:
        raise Http404("Address check not found.")
    observations = [source.observation for source in source_page]
    trip_urls = observation_trip_urls(case, observations)
    context = case_context(case, request.user)
    current = current_address_assessments(case, assessment_id=assessment.pk).exists()
    return render(
        request,
        "geo/address_review.html",
        context
        | {
            "nav_section": "processing",
            "assessment": assessment,
            "source_page": source_page,
            "source_rows": [(item, trip_urls.get(item.pk)) for item in observations],
            "lookup_url": finding_url(
                case.pk,
                assessment.lookup.run_id,
                assessment.details.get(
                    "candidate_finding_index", assessment.finding_index
                ),
                show_weak=True,
            ),
            "current": current,
            "can_mark_reviewed": (
                context["can_edit"]
                and current
                and assessment.outcome in REVIEW_OUTCOMES
                and assessment.reviewed_at is None
            ),
        },
    )


@product_login_required
@require_POST
@transaction.atomic
def mark_reviewed(request, case_id, assessment_id):
    case = get_case(request.user, case_id, edit=True, lock=True)
    assessment = get_object_or_404(
        TripAddressAssessment.objects.filter(
            case=case, lookup__case=case, lookup__run__case=case
        ),
        pk=assessment_id,
    )
    if (
        not current_address_assessments(case, assessment_id=assessment.pk)
        .filter(outcome__in=REVIEW_OUTCOMES)
        .exists()
    ):
        messages.warning(
            request,
            "This address check has changed. Open the current check in Processing.",
        )
        return redirect("core:analysis:processing", case_id=case.pk)
    if assessment.reviewed_at is None:
        assessment.reviewed_at = timezone.now()
        assessment.reviewed_by = request.user
        assessment.save(update_fields=("reviewed_at", "reviewed_by"))
        messages.success(request, "Address check marked reviewed.")
    return redirect(
        "geo:trip_address_review", case_id=case.pk, assessment_id=assessment.pk
    )
