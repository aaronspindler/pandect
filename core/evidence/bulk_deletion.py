"""Bounded, case-scoped planning and worker execution for admin bulk deletion."""

import hashlib
import json
from datetime import datetime, timedelta
from itertools import batched

from django.conf import settings
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import F
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from accounts.verification import has_verified_email
from cases.deletion import deletion_records
from cases.permissions import accessible_cases, get_case
from core.evidence import deletion
from core.evidence.queries import scoped_evidence
from core.models.task_delivery import TaskDelivery
from core.task_delivery import task

BULK_DELETION_ROW_LIMIT = 250_000
BULK_DELETION_BYTE_LIMIT = 64 * 1024**2
BULK_DELETION_SYNC_ROWS = 10_000
BULK_DELETION_TOO_LARGE = (
    "This selection exceeds the worker's safe deletion inventory limit. "
    "Select fewer records or ask an operator for help."
)
ACCESS_CHANGED = "Admin or case access changed. Start a new deletion review."
VERIFY_BEFORE_QUEUEING = (
    "Verify your email before confirming a deletion that runs in the background."
)
MAX_QUEUE_WAIT = timedelta(hours=1)
REVIEW_SALT = "core.evidence.bulk-deletion-inventory"


def plan_bulk_deletion(items, kind):
    groups = {}
    for item in items:
        groups.setdefault(item.case_id, []).append(item)
    row_limit = BULK_DELETION_ROW_LIMIT
    byte_limit = BULK_DELETION_BYTE_LIMIT
    plans = []
    for group in groups.values():
        plan = deletion.plan_deletions(
            group, kind, row_limit=row_limit, byte_limit=byte_limit
        )
        if plan.blocker == deletion.DELETION_TOO_LARGE:
            plan.blocker = BULK_DELETION_TOO_LARGE
        plans.append(plan)
        if plan.blocker:
            break
        row_limit = plan.collector.rows_left
        byte_limit -= plan.inventory_bytes
    return plans


def _review_identity(plans, actor, kind):
    digest = hashlib.sha256()
    for plan in plans:
        digest.update(
            json.dumps(
                [
                    str(plan.item.case_id),
                    sorted(str(item.pk) for item in plan.items),
                    plan.fingerprint,
                ]
            ).encode()
        )
    return [str(actor.pk), kind, digest.hexdigest()]


def review_revision(plans, actor, kind):
    return signing.dumps(_review_identity(plans, actor, kind), salt=REVIEW_SALT)


def matches_review(plans, revisions, actor, kind):
    if len(revisions) != 1:
        return False
    try:
        return signing.loads(revisions[0], salt=REVIEW_SALT) == _review_identity(
            plans, actor, kind
        )
    except signing.BadSignature, TypeError, ValueError:
        return False


def needs_worker(plans):
    return (
        bool(plans)
        and BULK_DELETION_ROW_LIMIT - plans[-1].collector.rows_left
        > BULK_DELETION_SYNC_ROWS
    )


def queue_bulk_deletion(actor, kind, plans, revisions):
    if not _authorized(actor):
        raise PermissionDenied(VERIFY_BEFORE_QUEUEING)
    return finish_bulk_deletion.enqueue(
        actor_id=str(actor.pk),
        kind=kind,
        case_ids=[str(plan.item.case_id) for plan in plans],
        selected_ids=[[str(item.pk) for item in plan.items] for plan in plans],
        revisions=revisions,
        expires_at=(timezone.now() + MAX_QUEUE_WAIT).isoformat(),
    )


def _authorized(actor):
    return (
        settings.DEBUG
        and actor is not None
        and actor.is_active
        and actor.is_staff
        and actor.is_superuser
        and has_verified_email(actor)
    )


def get_bulk_deletion(actor, kind, delivery_id):
    if not _authorized(actor):
        raise PermissionDenied
    delivery = get_object_or_404(
        TaskDelivery.objects.filter(
            task_path=finish_bulk_deletion.module_path,
            args_kwargs__kwargs__actor_id=str(actor.pk),
            args_kwargs__kwargs__kind=kind,
        )
        .annotate(case_ids=F("args_kwargs__kwargs__case_ids"))
        .defer("args_kwargs"),
        pk=delivery_id,
    )
    if accessible_cases(actor).filter(pk__in=delivery.case_ids).count() != len(
        delivery.case_ids
    ):
        raise Http404("Deletion request not found.")
    return delivery


@task(queue_name="analysis", atomic_dispatch=True)
@transaction.atomic
def finish_bulk_deletion(
    *, actor_id, kind, case_ids, selected_ids, revisions, expires_at
):
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
    actor = (
        get_user_model()
        .objects.select_for_update(no_key=True)
        .filter(pk=actor_id)
        .first()
    )
    if not _authorized(actor):
        return {"notice": ACCESS_CHANGED}
    if timezone.now() >= datetime.fromisoformat(expires_at):
        return {"notice": "The deletion request expired. Start a new deletion review."}
    try:
        cases = {
            case_id: get_case(actor, case_id, lock=True) for case_id in sorted(case_ids)
        }
    except Http404:
        return {"notice": ACCESS_CHANGED}
    items = []
    for case_id, ids in zip(case_ids, selected_ids, strict=True):
        case = cases[case_id]
        selected = scoped_evidence(case, kind).filter(pk__in=ids).order_by("pk")
        rows = list(deletion_records(selected, "title"))
        if len(rows) != len(ids):
            return {"notice": deletion.CHANGED}
        rows[0].case = case
        items.extend(rows)
    plans = plan_bulk_deletion(items, kind)
    if blocker := next((plan.blocker for plan in plans if plan.blocker), ""):
        return {"notice": blocker}
    if not matches_review(plans, revisions, actor, kind):
        return {"notice": deletion.CHANGED}
    for batch in batched(items, 500, strict=False):
        LogEntry.objects.log_actions(actor.pk, batch, DELETION)
    for plan in plans:
        deletion.execute_deletion(plan, actor)
    return {"deleted": len(items)}
