"""Review and delete a conversation through the normal evidence lifecycle."""

from collections import Counter
from datetime import timedelta
from itertools import batched

from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from accounts.verification import has_verified_email
from cases.deletion import deletion_records
from cases.permissions import accessible_cases, get_case
from core.evidence import deletion
from core.task_delivery import task
from phone.conversations import reported_pair
from phone.instagram_navigation import instagram_contexts
from phone.models import ConversationDeletion, InstagramThread, TextMessageEvidence

Status = ConversationDeletion.Status
REVIEW_LIFETIME = timedelta(days=1)
CONVERSATION_DELETION_ROW_LIMIT = 250_000
CONVERSATION_DELETION_BYTE_LIMIT = 64 * 1024**2
TOO_LARGE = (
    "This conversation exceeds the worker's safe deletion inventory limit. "
    "Ask an operator for help."
)


def _authorize(actor):
    if not (
        actor.is_active
        and actor.is_staff
        and actor.is_superuser
        and has_verified_email(actor)
    ):
        raise PermissionDenied


def get_conversation_deletion_target(actor, message_id, *, lock=False):
    _authorize(actor)
    return deletion.get_deletion_target(
        actor,
        get_object_or_404(
            TextMessageEvidence.objects.filter(case__in=accessible_cases(actor)).only(
                "case_id"
            ),
            pk=message_id,
        ).case_id,
        "text-message",
        message_id,
        lock=lock,
    )[1]


def instagram_deletion_thread(message):
    source_documents = (
        instagram_contexts(message.case)
        .filter(message=message)
        .values("source_document_id")
    )
    return InstagramThread.objects.filter(
        case_id=message.case_id, sources__document_id__in=source_documents
    ).first()


def conversation_label(message, *, instagram_thread=None):
    if instagram_thread is not None:
        return instagram_thread.title
    if message.group_source_id:
        return message.group_source.title
    return " ↔ ".join(
        sorted((str(message.sender), str(message.recipient)), key=str.casefold)
    )


def _active_reviews():
    return ConversationDeletion.objects.filter(expires_at__gt=timezone.now())


def get_conversation_deletion(actor, job_id, *, include_entries=False):
    _authorize(actor)
    reviews = (
        _active_reviews()
        .filter(actor=actor, case__in=accessible_cases(actor))
        .select_related("case", "delivery")
    )
    if not include_entries:
        reviews = reviews.defer("entries")
    return get_object_or_404(reviews, pk=job_id)


def _lock_job(actor, job_id, case_id):
    case = get_case(actor, case_id, lock=True)
    job = get_object_or_404(
        _active_reviews().select_for_update().defer("entries"),
        pk=job_id,
        case=case,
        actor=actor,
    )
    return case, job


@transaction.atomic
def start_conversation_deletion(actor, message_id):
    message = get_conversation_deletion_target(actor, message_id, lock=True)
    instagram_thread = instagram_deletion_thread(message)
    target_kind = "instagram" if instagram_thread is not None else ""
    if instagram_thread is not None:
        first_id, second_id = instagram_thread.pk, None
    elif message.group_source_id:
        first_id, second_id = message.group_source_id, None
    else:
        first_id, second_id = sorted((message.sender_id, message.recipient_id))
    expires_at = timezone.now() + REVIEW_LIFETIME
    reviews = _active_reviews().filter(
        actor=actor,
        case_id=message.case_id,
        first_id=first_id,
        second_id=second_id,
        target_kind=target_kind,
    )
    for job in (
        reviews.filter(status__in=(Status.PREPARING, Status.REVIEW, Status.DELETING))
        .select_related("delivery")
        .defer("entries")
    ):
        if not job.interrupted:
            return job
        # Fence a delayed delivery before replacing its request.
        job.delete()
    job = ConversationDeletion.objects.create(
        case_id=message.case_id,
        actor=actor,
        anchor_id=message.pk,
        first_id=first_id,
        second_id=second_id,
        target_kind=target_kind,
        label=conversation_label(message, instagram_thread=instagram_thread),
        expires_at=expires_at,
    )
    _enqueue(job)
    expire_conversation_deletion.using(run_after=expires_at).enqueue(str(job.pk))
    return job


@transaction.atomic
def confirm_conversation_deletion(actor, job_id, fingerprint):
    review = get_conversation_deletion(actor, job_id)
    if review.status != Status.REVIEW or review.fingerprint != fingerprint:
        return review
    _, job = _lock_job(actor, review.pk, review.case_id)
    if job.status == Status.REVIEW and job.fingerprint == fingerprint:
        job.status = Status.DELETING
        job.notice = ""
        _enqueue(job)
    return job


def _enqueue(job):
    job.delivery = process_conversation_deletion.enqueue(str(job.pk), job.status)
    job.save(update_fields=["status", "notice", "delivery"])


def _plan(case, job):
    messages = TextMessageEvidence.objects.filter(case=case).order_by("pk")
    if job.target_kind == "instagram":
        pair = None
        members = instagram_contexts(case).filter(
            source_document__instagram_source__thread_id=job.first_id
        )
        messages = messages.filter(pk__in=members.values("message_id"))
    elif job.second_id is None:
        pair = None
        messages = messages.filter(group_source_id=job.first_id)
    else:
        pair = (job.first_id, job.second_id)
        messages = messages.filter(reported_pair(*pair))
    items = list(
        deletion_records(messages, "title")[: CONVERSATION_DELETION_ROW_LIMIT + 1]
    )
    if not items:
        return None, "There are no messages left in this conversation."
    if len(items) > CONVERSATION_DELETION_ROW_LIMIT:
        return None, TOO_LARGE
    items[0].case = case
    plan = deletion.plan_deletions(
        items,
        "text-message",
        row_limit=CONVERSATION_DELETION_ROW_LIMIT,
        byte_limit=CONVERSATION_DELETION_BYTE_LIMIT,
        conversation_pair=pair,
    )
    return (
        plan,
        TOO_LARGE if plan.blocker == deletion.DELETION_TOO_LARGE else plan.blocker,
    )


def _stop(job, notice):
    job.status = Status.FAILED
    job.notice = notice
    job.entries = []
    job.save(update_fields=["status", "notice", "entries"])


@task(
    queue_name="analysis",
    atomic_dispatch=True,
    log_target=("ConversationDeletion", "job_id"),
)
@transaction.atomic
def process_conversation_deletion(job_id, expected_status):
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
    identity = (
        _active_reviews()
        .filter(pk=job_id, status=expected_status)
        .values("actor_id", "case_id")
        .first()
    )
    if identity is None:
        return
    actor = (
        get_user_model()
        .objects.select_for_update(no_key=True)
        .filter(pk=identity["actor_id"])
        .first()
    )
    if actor is None:
        return
    try:
        _authorize(actor)
        case, job = _lock_job(actor, job_id, identity["case_id"])
    except PermissionDenied, Http404:
        pending = _active_reviews().filter(pk=job_id, status=expected_status)
        if job := pending.select_for_update().defer("entries").first():
            _stop(
                job,
                "Access changed. Start a new review with current case access.",
            )
        return
    if job.status != expected_status:
        return
    plan, blocker = _plan(case, job)
    if blocker:
        _stop(job, blocker)
        return
    if job.status == Status.DELETING and plan.fingerprint == job.fingerprint:
        for items in batched(plan.items, 500, strict=False):
            LogEntry.objects.log_actions(actor.pk, items, DELETION)
        deletion.execute_deletion(plan, actor)
        job.status = Status.DONE
        job.entries = []
        job.save(update_fields=["status", "entries"])
        return
    job.notice = deletion.CHANGED if job.status == Status.DELETING else ""
    job.status = Status.REVIEW
    job.message_count = len(plan.items)
    job.fingerprint = plan.fingerprint
    job.counts = dict(plan.counts)
    job.record_counts = sorted(
        Counter(
            entry["type"]
            for entry in plan.entries
            if entry["action"] == "Delete record"
        ).items()
    )
    job.entries = plan.entries
    job.save(
        update_fields=[
            "notice",
            "status",
            "message_count",
            "fingerprint",
            "counts",
            "record_counts",
            "entries",
        ]
    )


@task(log_target=("ConversationDeletion", "job_id"))
def expire_conversation_deletion(job_id):
    ConversationDeletion.objects.filter(
        pk=job_id, expires_at__lte=timezone.now()
    ).delete()
