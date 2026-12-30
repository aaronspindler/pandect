"""Manage private digest subscriptions and reopen their case links."""

from django import forms
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)

from accounts.verification import has_verified_email
from config.access import product_login_required
from core.analysis.catalogue import finding_queryset, resolved_findings
from core.analysis.execution import requires_inference
from core.analysis.navigation import retained_finding_url
from core.evidence.citation_navigation import citation_link
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence.types import KIND_LABELS
from core.models import AnalysisReview

from .digests import (
    LIMIT,
    current_subscription,
    delivery_problem,
    next_cutoff,
    schedule,
)
from .models import CaseDigest, DigestSubscription
from .permissions import get_case, get_case_for_verified_user
from .responses import render_case


class DigestForm(forms.ModelForm):
    class Meta:
        model = DigestSubscription
        fields = ["topics", "weekday", "include_briefs"]


@product_login_required
@require_safe
@never_cache
def index(request, case_id):
    case = get_case(request.user, case_id)
    plan = (
        current_subscription(case, request.user.pk).select_related("delivery").first()
    )
    history = members = None
    if plan and plan.window_start:
        history = Paginator(
            plan.digests.only(
                "subscription_id", "starts_at", "cutoff", "published_at"
            ).order_by("-cutoff"),
            12,
        ).get_page(request.GET.get("page"))
    if case.owner_id == request.user.pk:
        members = Paginator(
            case.memberships.select_related("user", "digest_subscription").order_by(
                "user__username", "pk"
            ),
            25,
        ).get_page(request.GET.get("members"))
    return render_case(
        request,
        "cases/digests.html",
        case,
        plan=plan,
        history=history,
        members=members,
        cutoff=next_cutoff(plan) if history is not None else None,
        problem=delivery_problem(plan) if plan else "",
    )


@product_login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def offer(request, case_id, membership_id=None):
    posting = request.method == "POST"
    case = get_case(request.user, case_id, owner=True, lock=posting)
    if posting:
        get_case_for_verified_user(request.user.pk, case_id)
    member = (
        get_object_or_404(case.memberships.select_related("user"), pk=membership_id)
        if membership_id
        else None
    )
    recipient = member.user if member else case.owner
    if posting and member and request.POST.get("recipient") != str(recipient.pk):
        messages.error(request, "The recipient changed. Choose a collaborator again.")
        return redirect("cases:digests", case.pk)
    if not recipient.is_active or not has_verified_email(recipient):
        messages.error(request, "The recipient needs an active, verified account.")
        return redirect("cases:digests", case.pk)
    if case.digest_subscriptions.filter(recipient=recipient).exists():
        messages.info(
            request, "This recipient already has a weekly digest or a pending offer."
        )
        return redirect("cases:digests", case.pk)
    form = DigestForm(request.POST if posting else None)
    if posting and form.is_valid():
        plan = form.save(commit=False)
        plan.case = case
        plan.offered_by = case.owner
        plan.recipient = recipient
        plan.membership = member
        plan.save()
        if member:
            messages.success(
                request, "Digest offered. The recipient can opt in on Case digests."
            )
        else:
            schedule(plan, timezone.now())
            messages.success(request, "Your weekly digest has started.")
        return redirect("cases:digests", case.pk)
    return render_case(
        request, "cases/digest_offer.html", case, form=form, member=member
    )


@product_login_required
@require_POST
@transaction.atomic
def action(request, case_id, subscription_id):
    # Reload the account after waiting for a concurrent case change.
    get_case(request.user, case_id, lock=True)
    case = get_case_for_verified_user(request.user.pk, case_id)
    choice = request.POST.get("action")
    plans = current_subscription(case, request.user.pk)
    if choice == "stop" and request.user.pk == case.owner_id:
        plans = case.digest_subscriptions
    plan = get_object_or_404(plans.select_related("delivery"), pk=subscription_id)
    if choice == "decline":
        if plan.window_start:
            messages.info(
                request,
                "Already started. Review your digest before stopping it.",
            )
        else:
            plan.delete()
            messages.success(request, "Weekly digest declined.")
    elif choice == "stop":
        plan.delete()
        messages.success(
            request, "Digest stopped. This subscription and its digests were removed."
        )
    elif choice == "accept":
        if not plan.window_start:
            schedule(plan, timezone.now())
            messages.success(request, "Your weekly digest has started.")
    elif choice == "retry":
        if delivery_problem(plan) and request.POST.get("delivery") == str(
            plan.delivery_id or ""
        ):
            schedule(plan, plan.window_start)
            messages.success(request, "Delivery queued again for the same period.")
        else:
            messages.info(request, "Check the latest delivery status.")
    else:
        raise Http404
    return redirect("cases:digests", case.pk)


def _originals(digest, case, origin):
    pairs = digest.evidence[:LIMIT]
    records = {}
    for kind in {kind for kind, _ in pairs}:
        keys = [key for source, key in pairs if source == kind]
        rows = active_at_cutoff(scoped_evidence(case, kind), kind, digest.cutoff)
        for item in rows.filter(
            pk__in=keys, created_at__gte=digest.starts_at, created_at__lt=digest.cutoff
        ).only("title", "created_at"):
            item.digest_kind = kind
            item.kind_label = KIND_LABELS[kind]
            item.anchor = f"original-{kind}-{item.pk}"
            item.url = citation_link(
                reverse("core:evidence:detail", args=[case.pk, kind, item.pk]),
                origin + "#" + item.anchor,
                case.pk,
                "Back to digest",
            )
            records[kind, str(item.pk)] = item
    return [records.get((kind, key)) for kind, key in pairs]


def _decisions(digest, case, origin):
    keys = digest.reviews[:LIMIT]
    if not keys:
        return []
    reviews = (
        AnalysisReview.objects.filter(
            case=case,
            result__case=case,
            result__run__case=case,
            pk__in=keys,
            created_at__gte=digest.starts_at,
            created_at__lt=digest.cutoff,
        )
        .select_related("reviewed_by__historical_attribution")
        .defer("comment")
    )
    # Several reviews may refer to one item. Resolve its exact citations once,
    # without opening original files or loading other items in a large result.
    selected = Q(pk__in=[])
    for review in reviews:
        selected |= Q(result_id=review.result_id, item_index=review.item_index)
    findings = (
        finding_queryset(
            case,
            {"history": "all", "weak": "1"},
            include_run_details=True,
            through=digest.cutoff,
        )
        .filter(selected)
        .annotate(run_id=F("result__run_id"))
        .only("result_id", "item_index", "label", "weak")
    )
    available = {
        (item.result_id, item.item_index): (item, run, warning)
        for item, run, sources, warning in resolved_findings(
            case, findings, references_only=True, through=digest.cutoff
        )
        if sources
    }
    rows = {}
    for review in reviews:
        if match := available.get((review.result_id, review.item_index)):
            item, run, review.warning = match
            review.label = item.label
            review.partial = run.status == "partial"
            review.uses_ai = requires_inference(run.operation, run.parameters)
            review.url = citation_link(
                retained_finding_url(
                    case.pk, run, item.item_index, show_weak=item.weak
                ),
                origin + f"#decision-{review.pk}",
                case.pk,
                "Back to digest",
            )
            rows[str(review.pk)] = review
    return [rows.get(key) for key in keys]


@product_login_required
@require_safe
@never_cache
def detail(request, case_id, digest_id):
    case = get_case(request.user, case_id)
    plans = current_subscription(case, request.user.pk).filter(
        window_start__isnull=False
    )
    digest = get_object_or_404(
        CaseDigest.objects.select_related("subscription"),
        subscription__in=plans,
        pk=digest_id,
    )
    origin = reverse("cases:digest", args=[case.pk, digest.pk])
    evidence = _originals(digest, case, origin)
    reviews = _decisions(digest, case, origin)
    briefs = (
        case.brief_revisions.filter(
            pk__in=digest.briefs[:LIMIT],
            reviewed_at__gte=digest.starts_at,
            reviewed_at__lt=digest.cutoff,
        )
        .only("case_id", "title", "number", "reviewed_at")
        .order_by("-reviewed_at", "pk")
    )
    briefs = list(briefs)
    case = get_case_for_verified_user(request.user.pk, case_id)
    if (
        not current_subscription(case, request.user.pk)
        .filter(pk=digest.subscription_id, window_start__isnull=False)
        .exists()
    ):
        raise Http404
    return render_case(
        request,
        "cases/digest.html",
        case,
        digest=digest,
        plan=digest.subscription,
        limit=LIMIT,
        evidence=evidence,
        reviews=reviews,
        briefs=briefs,
        missing_briefs=len(briefs) < len(digest.briefs[:LIMIT]),
    )
