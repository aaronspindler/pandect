"""Weekly in-product delivery. No mail, external lookups or new analysis."""

from datetime import UTC, timedelta

from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef, Value
from django.http import Http404
from django.utils import timezone

from accounts.verification import has_verified_email
from core.evidence.queries import scoped_evidence
from core.evidence.types import KINDS
from core.models import AnalysisFinding, AnalysisReview
from core.models.task_delivery import TaskStatus
from core.task_delivery import task

from .activity import work_status
from .models import Case, CaseDigest, DigestSubscription
from .permissions import get_case_for_verified_user

LIMIT = 20


def next_cutoff(plan):
    start = plan.window_start.astimezone(UTC)
    days = (plan.weekday - start.weekday()) % 7 or 7
    return start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
        days=days
    )


def schedule(plan, start):
    plan.window_start = start
    plan.delivery = publish_digest.using(run_after=next_cutoff(plan)).enqueue(
        str(plan.pk), start.isoformat()
    )
    plan.save(update_fields=["window_start", "delivery"])


def delivery_problem(plan):
    if not plan.window_start:
        return ""
    job = plan.delivery
    if not job or job.status in (TaskStatus.FAILED, TaskStatus.SUCCESSFUL):
        return "Delivery failed"
    if timezone.now() > max(next_cutoff(plan), job.enqueued_at) + timedelta(hours=1):
        return "Delivery is overdue"
    return ""


def current_subscription(case, recipient_id):
    plans = case.digest_subscriptions.filter(
        offered_by_id=case.owner_id, recipient_id=recipient_id
    )
    if recipient_id == case.owner_id:
        return plans.filter(membership=None)
    return plans.filter(membership__case=case, membership__user_id=recipient_id)


def _originals(case, window):
    # Bound each type before sorting the ten streams. The extra row signals a gap.
    queries = [
        scoped_evidence(case, kind)
        .filter(**window)
        .annotate(kind=Value(kind))
        .order_by("-created_at", "pk")
        .values_list("created_at", "kind", "id")[: LIMIT + 1]
        for kind in KINDS
    ]
    newest = (
        queries[0].union(*queries[1:], all=True).order_by("-created_at", "kind", "id")
    )
    return [[kind, str(key)] for _, kind, key in newest[: LIMIT + 1]]


def _snapshot(case, plan, cutoff):
    window = {"created_at__gte": plan.window_start, "created_at__lt": cutoff}
    digest = CaseDigest(
        subscription=plan,
        starts_at=plan.window_start,
        cutoff=cutoff,
        processing_pending=work_status(case)["active"],
    )
    if plan.topics != plan.Topics.REVIEWS:
        digest.evidence = _originals(case, window)
    if plan.topics != plan.Topics.EVIDENCE:
        # Report-only decisions also have item indexes. Exclude them before
        # taking the newest page so they cannot displace reviewed findings.
        finding = AnalysisFinding.objects.filter(
            case=case,
            result_id=OuterRef("result_id"),
            item_index=OuterRef("item_index"),
            hidden_from_catalogue=False,
        ).exclude(
            catalogue_visibility=AnalysisFinding.CatalogueVisibility.REPORT_DETAIL
        )
        reviews = AnalysisReview.objects.filter(
            Exists(finding),
            case=case,
            result__case=case,
            result__run__case=case,
            **window,
        ).order_by("-created_at", "pk")
        digest.reviews = [
            str(key) for key in reviews.values_list("pk", flat=True)[: LIMIT + 1]
        ]
    if plan.include_briefs:
        issued = case.brief_revisions.filter(
            reviewed_at__gte=plan.window_start, reviewed_at__lt=cutoff
        ).order_by("-reviewed_at", "pk")
        digest.briefs = [
            str(key) for key in issued.values_list("pk", flat=True)[: LIMIT + 1]
        ]
    return digest


def _eligible_case(plan):
    try:
        case = get_case_for_verified_user(plan.recipient_id, plan.case_id)
    except PermissionDenied, Http404:
        return None
    if not case.owner.is_active or not has_verified_email(case.owner):
        return None
    if (
        current_subscription(case, plan.recipient_id)
        .filter(pk=plan.pk, window_start=plan.window_start)
        .exists()
    ):
        return case
    return None


@task(atomic_dispatch=True, log_target=("DigestSubscription", "subscription_id"))
def publish_digest(subscription_id, start):
    plan = DigestSubscription.objects.filter(pk=subscription_id).first()
    if not plan or not plan.window_start or plan.window_start.isoformat() != start:
        return
    cutoff = next_cutoff(plan)
    if timezone.now() < cutoff or not (case := _eligible_case(plan)):
        return
    digest = _snapshot(case, plan, cutoff)
    # All consent changes take this lock first. Recheck after gathering the
    # window so a stop, removal or competing retry wins before publication.
    if not Case.objects.select_for_update().filter(pk=case.pk).exists():
        return
    if not _eligible_case(plan):
        return
    digest.save()
    schedule(plan, cutoff)
