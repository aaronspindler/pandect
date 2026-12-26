from collections import defaultdict

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import CharField, Exists, OuterRef, Prefetch, Value
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)

from cases.external import external_services_allowed
from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.evidence.queries import scoped_evidence
from core.evidence.types import KIND_LABELS
from people.models import Person
from socialmedia.captures import profile_captures
from socialmedia.models import SherlockReview
from socialmedia.navigation import (
    RESULTS_PER_PAGE,
    profile_review_url,
    scan_params,
    scan_url,
)
from socialmedia.sherlock_forms import SherlockEvidenceForm, SherlockScanForm
from socialmedia.sherlock_jobs import (
    queue_scan,
    retry_scan,
    review_candidate,
    safe_profile_url,
    scan_error_code,
    scan_refresh_ms,
    scan_status,
)
from socialmedia.views import person_accounts_url
from ui.live import render_live

SCAN_LABELS = {
    "queued": "Queued",
    "running": "Scanning",
    "complete": "Complete",
    "failed": "Failed",
}
SITE_LABELS = {
    "found": "Matches",
    "not_found": "No match",
    "skipped": "Skipped",
    "blocked": "Blocked",
    "failed": "Failed",
}


def _scope(request, case_id, person_id, scan_id=None, *, edit=False):
    case = get_case(request.user, case_id, edit=edit)
    person = get_object_or_404(Person, pk=person_id, case=case)
    scan = get_object_or_404(person.sherlock_scans, pk=scan_id) if scan_id else None
    return case, person, scan


def _context(request, case, person):
    return case_context(case, request.user) | {
        "external_services_allowed": external_services_allowed(case),
        "person": person,
        "person_url": person_accounts_url(request, person),
        "scans_url": scan_url(request, person),
        "scan_list_params": scan_params(request),
    }


def _add_errors(form, error):
    for message in error.messages:
        form.add_error(None, message)


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
def scan_list(request, case_id, person_id):
    submit = request.method == "POST"
    case, person, _ = _scope(request, case_id, person_id, edit=submit)
    context = _context(request, case, person)
    form = None
    if context["can_edit"] and context["external_services_allowed"]:
        form = SherlockScanForm(request.POST if submit else None, person=person)
        if submit and form.is_valid():
            try:
                scan = queue_scan(request.user, person, form.cleaned_data["username"])
            except ValidationError as error:
                _add_errors(form, error)
            else:
                return redirect(scan_url(request, person, scan))
    scans = Paginator(
        person.sherlock_scans.order_by("-created_at", "-pk"), 25
    ).get_page(request.GET.get("scan_page"))
    for scan in scans:
        scan.display_status = SCAN_LABELS[scan_status(scan)]
    return render(
        request,
        "socialmedia/sherlock_scans.html",
        context | {"form": form, "scans": scans},
        status=400 if submit else 200,
    )


def _site_coverage(scan):
    grouped = {state: [] for state in SITE_LABELS}
    for status, site in scan.site_results.order_by("site").values_list(
        "status", "site"
    ):
        grouped[status].append(site)
    return [
        {"label": SITE_LABELS[status], "sites": sites, "count": len(sites)}
        for status, sites in grouped.items()
    ]


def _link_citations(case, reviews):
    identifiers = defaultdict(set)
    for review in reviews:
        if review.evidence_id and review.evidence_kind in KIND_LABELS:
            identifiers[review.evidence_kind].add(review.evidence_id)
    checksums = {
        (kind, identifier): checksum or ""
        for kind, pks in identifiers.items()
        for identifier, checksum in scoped_evidence(case, kind)
        .filter(pk__in=pks)
        .values_list("pk", "sha256")
    }
    for review in reviews:
        key = (review.evidence_kind, review.evidence_id)
        review.evidence_url = (
            reverse("core:evidence:detail", args=[case.pk, *key])
            if checksums.get(key) == review.evidence_sha256
            else ""
        )


def _results_context(request, case, person, scan):
    show_all = request.GET.get("results") == "all"
    as_of = timezone.now()
    status = scan_status(scan, as_of=as_of)
    error_code = scan_error_code(scan, as_of=as_of)
    hits = scan.site_results.filter(status="found", candidate__person=person)
    pending = hits.filter(candidate__status="pending")
    rows = (
        (hits if show_all else pending)
        .order_by("site", "pk")
        .select_related("candidate")
        .annotate(
            has_material=Exists(
                profile_captures(case).filter(
                    hit__candidate_id=OuterRef("candidate_id")
                )
            )
        )
    )
    rows = rows.prefetch_related(
        Prefetch(
            "candidate__reviews",
            queryset=SherlockReview.objects.filter(scan__person=person).select_related(
                "reviewed_by__historical_attribution"
            )[:1],
            to_attr="latest_reviews",
        )
    )
    results = Paginator(rows, RESULTS_PER_PAGE).get_page(request.GET.get("result_page"))
    reviews = []
    for row in results:
        row.profile_url = safe_profile_url(row.candidate.profile_url)
        latest = row.candidate.latest_reviews
        row.review = latest[0] if latest else None
        reviews.extend(latest)
    _link_citations(case, reviews)
    can_retry = (
        status == "failed"
        and external_services_allowed(case)
        and error_code != "access_removed"
        and (
            person.sherlock_scans.filter(username=scan.username)
            .values_list("pk", flat=True)
            .first()
            == scan.pk
        )
    )
    return {
        "scan": scan,
        "scan_state": status,
        "scan_state_label": SCAN_LABELS[status],
        "scan_running": status in ("queued", "running"),
        "scan_refresh_ms": (
            scan_refresh_ms(scan.expires_at)
            if status in ("queued", "running")
            else None
        ),
        "scan_error_code": error_code,
        "scan_can_retry": can_retry,
        "coverage": _site_coverage(scan) if status == "complete" else (),
        "results": results,
        "show_all": show_all,
        "total_hits": results.paginator.count if show_all else hits.count(),
        "pending_hits": pending.count() if show_all else results.paginator.count,
    }


@product_login_required
@require_safe
def scan_detail(request, case_id, person_id, scan_id):
    case, person, scan = _scope(request, case_id, person_id, scan_id)
    return render_live(
        request,
        "socialmedia/sherlock_scan.html",
        _context(request, case, person) | _results_context(request, case, person, scan),
    )


@product_login_required
@require_POST
def scan_retry(request, case_id, person_id, scan_id):
    _, person, scan = _scope(request, case_id, person_id, scan_id, edit=True)
    try:
        attempt = retry_scan(request.user, scan)
    except ValidationError as error:
        messages.error(request, error.messages[0])
        return redirect(scan_url(request, person, scan, review_filters=True))
    return redirect(scan_url(request, person, attempt))


def _candidate(person, scan, candidate_id):
    return get_object_or_404(
        scan.site_results.select_related("candidate"),
        status="found",
        candidate_id=candidate_id,
        candidate__person=person,
    ).candidate


def _next_profile(request, person, scan, candidate):
    pending = (
        scan.site_results.filter(
            status="found", candidate__person=person, candidate__status="pending"
        )
        .select_related("candidate")
        .order_by("site", "pk")
    )
    following = pending.filter(site__gt=candidate.site).first() or pending.first()
    if following is None:
        return redirect(
            scan_url(request, person, scan, review_filters=True) + "#profiles"
        )
    return redirect(profile_review_url(request, person, scan, following.candidate))


@product_login_required
@require_POST
def candidate_decide(request, case_id, person_id, scan_id, candidate_id):
    _, person, scan = _scope(request, case_id, person_id, scan_id, edit=True)
    decision = request.POST.get("decision")
    confirmation = {
        "attached": "Social account attached.",
        "dismissed": "Profile dismissed.",
        "pending": "Profile reopened for review.",
    }
    if decision not in confirmation:
        messages.error(request, "Choose a review action.")
    else:
        try:
            candidate = review_candidate(
                request.user,
                scan,
                candidate_id,
                decision,
                expected_status=request.POST.get("expected_status"),
                expected_review_id=request.POST.get("expected_review_id"),
            )
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(request, confirmation[decision])
            return _next_profile(request, person, scan, candidate)
    return redirect(scan_url(request, person, scan, review_filters=True) + "#profiles")


def _evidence_picker(case, request):
    query = request.GET.get("evidence_q", "").strip()[:200]
    kind = request.GET.get("evidence_type", "")
    if kind not in KIND_LABELS:
        kind = ""
    choices = []
    for current_kind in [kind] if kind else KIND_LABELS:
        records = scoped_evidence(case, current_kind).filter(is_archived=False)
        if query:
            records = records.filter(title__icontains=query)
        choices.append(
            records.order_by()
            .annotate(kind=Value(current_kind, output_field=CharField()))
            .values("id", "title", "created_at", "kind")
        )
    results = (
        choices[0].union(*choices[1:], all=True).order_by("-created_at", "kind", "id")
    )
    evidence = Paginator(results, 25).get_page(request.GET.get("evidence_page"))
    for row in evidence:
        row["label"] = KIND_LABELS[row["kind"]]
        row["ref"] = f"{row['kind']}:{row['id']}"
        row["url"] = reverse(
            "core:evidence:detail", args=[case.pk, row["kind"], row["id"]]
        )
    return {
        "evidence": evidence,
        "evidence_query": query,
        "evidence_kind": kind,
        "evidence_types": KIND_LABELS.items(),
        "picker_query": scan_params(request, review_filters=True).items(),
    }


def _changed_attachment(request, person, scan, candidate):
    messages.error(request, "Review the newer decision before making another change.")
    return redirect(profile_review_url(request, person, scan, candidate, show_all=True))


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
def candidate_attach(request, case_id, person_id, scan_id, candidate_id):
    case, person, scan = _scope(request, case_id, person_id, scan_id, edit=True)
    candidate = _candidate(person, scan, candidate_id)
    return_url = scan_url(request, person, scan, review_filters=True) + "#profiles"
    if candidate.status == "dismissed" or candidate.social_account_id:
        return _changed_attachment(request, person, scan, candidate)
    submit = request.method == "POST"
    latest_review_id = candidate.reviews.values_list("pk", flat=True).first()
    if submit and (
        request.POST.get("expected_status") != candidate.status
        or (request.POST.get("expected_review_id") or "") != str(latest_review_id or "")
    ):
        return _changed_attachment(request, person, scan, candidate)
    form = SherlockEvidenceForm(request.POST if submit else None)
    if submit and form.is_valid():
        kind, identifier = form.cleaned_data["evidence"]
        try:
            review_candidate(
                request.user,
                scan,
                candidate.pk,
                "attached",
                expected_status=request.POST.get("expected_status"),
                expected_review_id=request.POST.get("expected_review_id"),
                evidence_kind=kind,
                evidence_id=identifier,
            )
        except ValidationError as error:
            if error.code == "stale":
                return _changed_attachment(request, person, scan, candidate)
            _add_errors(form, error)
        else:
            messages.success(request, "Social account attached.")
            return _next_profile(request, person, scan, candidate)
    return render(
        request,
        "socialmedia/sherlock_attach.html",
        _context(request, case, person)
        | _evidence_picker(case, request)
        | {
            "candidate": candidate,
            "scan_url": return_url,
            "form": form,
            "latest_review_id": latest_review_id,
        },
        status=400 if submit else 200,
    )


@product_login_required
@require_safe
def candidate_history(request, case_id, person_id, scan_id, candidate_id):
    case, person, scan = _scope(request, case_id, person_id, scan_id)
    candidate = _candidate(person, scan, candidate_id)
    reviews = Paginator(
        candidate.reviews.filter(scan__person=person).select_related(
            "reviewed_by__historical_attribution", "scan"
        ),
        25,
    ).get_page(request.GET.get("review_page"))
    _link_citations(case, list(reviews))
    captures = Paginator(
        profile_captures(case)
        .filter(hit__candidate=candidate)
        .select_related("image", "text", "document")
        .defer("text__body")
        .order_by("-collected_at", "pk"),
        25,
    ).get_page(request.GET.get("material_page"))
    for capture in captures:
        capture.kind = (
            "text" if capture.text_id else "image" if capture.image_id else "document"
        )
        capture.original = getattr(capture, capture.kind)
    return render(
        request,
        "socialmedia/sherlock_history.html",
        _context(request, case, person)
        | {
            "candidate": candidate,
            "profile_url": safe_profile_url(candidate.profile_url),
            "reviews": reviews,
            "captures": captures,
            "scan_url": scan_url(request, person, scan, review_filters=True)
            + "#profiles",
        },
    )
