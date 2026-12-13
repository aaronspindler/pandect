"""Save, page and download the exact inventory reviewed by the operator."""

import json
from datetime import timedelta
from itertools import batched

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F
from django.db.models.functions import JSONObject
from django.http import StreamingHttpResponse
from django.utils import timezone

from cases.permissions import get_case
from core.evidence.deletion import CHANGED
from core.evidence.deletion_plan import DeletionPlan
from core.models import AnalysisRun, ChatTurn, DeletionReview
from core.tasks import expire_deletion_review

REVIEW_PAGE_SIZE = 50


class ReviewedDeletionEntries:
    def __init__(self, review):
        self.review = review

    def count(self):
        return self.review.entry_count

    def __getitem__(self, page_slice):
        return self.review.page_entries


def load_deletion_review(request, case, item, kind):
    reviewed = request.GET.get("review_revision")
    if not reviewed or not request.GET.get("review_page"):
        return None
    try:
        page = int(request.GET["review_page"])
    except ValueError:
        return None
    if not 1 <= page < 2**31 or _review_in_flight(case):
        return None
    review = (
        DeletionReview.objects.filter(
            case=case,
            actor=request.user,
            kind=kind,
            evidence_id=item.pk,
            expires_at__gt=timezone.now(),
            versions=JSONObject(
                **{
                    name: F(f"case__activity__{name}")
                    for name in case.activity.versions()
                }
            ),
        )
        .defer("pages")
        .annotate(page_entries=F(f"pages__{page - 1}"))
        .first()
    )
    if review and review.page_entries:
        plan = DeletionPlan(
            [item],
            kind,
            None,
            entries=ReviewedDeletionEntries(review),
            counts=review.counts,
            fingerprint=review.fingerprint,
            analysis_count=review.analysis_count,
        )
        if plan.matches(reviewed, request.user):
            return plan
    return None


@transaction.atomic
def save_deletion_review(case, actor, plan):
    if plan.blocker or len(plan.entries) <= REVIEW_PAGE_SIZE:
        return
    versions = case.activity.versions()
    current = get_case(actor, case.pk, lock=True)
    # The joined activity row can have been read before waiting for the case lock.
    current.activity.refresh_from_db()
    if current.activity.versions() != versions or _review_in_flight(current):
        return
    now = timezone.now()
    DeletionReview.objects.filter(case=case, expires_at__lte=now).delete()
    expires_at = now + timedelta(minutes=10)
    review, _ = DeletionReview.objects.update_or_create(
        case=case,
        actor=actor,
        kind=plan.kind,
        evidence_id=plan.item.pk,
        defaults={
            "fingerprint": plan.fingerprint,
            "versions": versions,
            "counts": dict(plan.counts),
            "analysis_count": plan.analysis_count,
            "entry_count": len(plan.entries),
            "pages": [
                list(page)
                for page in batched(plan.entries, REVIEW_PAGE_SIZE, strict=False)
            ],
            "expires_at": expires_at,
        },
    )
    expire_deletion_review.using(run_after=expires_at).enqueue(str(review.pk))


def _review_in_flight(case):
    # Gateway usage can be added while a run or chat turn is already active,
    # without moving its activity revision again until the stage completes.
    return AnalysisRun.objects.filter(case=case, status="running").exists() or (
        ChatTurn.objects.filter(case=case, status="running").exists()
    )


def deletion_review_context(request, plan):
    reviewed = request.GET.get("review_revision")
    changed = bool(reviewed and not plan.matches(reviewed, request.user))
    page = Paginator(plan.entries, REVIEW_PAGE_SIZE).get_page(
        1 if changed else request.GET.get("review_page")
    )
    params = request.GET.copy()
    params.pop("download", None)
    params["review_revision"] = plan.revision(request.user)
    links = {}
    for label, number in (
        ("previous", page.previous_page_number() if page.has_previous() else None),
        ("next", page.next_page_number() if page.has_next() else None),
    ):
        if number is not None:
            params["review_page"] = number
            links[label] = "?" + params.urlencode()
    params.pop("review_page", None)
    params["download"] = "manifest"
    return {
        "deletion_plan": plan,
        "deletion_page": page,
        "deletion_links": links,
        "deletion_download_url": "?" + params.urlencode(),
        "deletion_revision": plan.revision(request.user),
        "inventory_changed": CHANGED if changed and request.method == "GET" else "",
    }


def deletion_manifest_response(plan):
    payload = {
        "schema": "pandect.evidence-deletion.v1",
        "case_id": str(plan.item.case_id),
        "fingerprint": plan.fingerprint,
        "evidence_id": str(plan.item.pk),
        "counts": dict(plan.counts),
        "entries": plan.entries,
    }
    # Linux WebKit can render JSON attachments inline; use a download MIME type.
    response = StreamingHttpResponse(
        json.JSONEncoder().iterencode(payload), content_type="application/octet-stream"
    )
    response["Content-Disposition"] = (
        f'attachment; filename="deletion-{plan.item.pk}.json"'
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
