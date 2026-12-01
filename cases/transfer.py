"""Authorize and schedule private case transfers."""

from datetime import timedelta
from hashlib import blake2s
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection, connections, transaction
from django.db.models import Q, Sum
from django.http import Http404
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from accounts.verification import has_verified_email
from core.evidence.uploads import TRANSFER_MULTIPART_OVERHEAD

from .models import CaseTransfer, CaseTransferDeletion, CaseTransferReceipt
from .permissions import get_case
from .transfer_archive import (
    IDENTITY,
    TransferError,
    generate_identity,
    tools_available,
    wrap_identity,
)
from .transfer_storage import (
    exclusive_writer,
    filesystem_available,
    workspace,
    write_new,
)

Direction = CaseTransfer.Direction
Status = CaseTransfer.Status
LIFETIME = timedelta(hours=24)
UPLOAD_LEASE = timedelta(minutes=10)


def enabled():
    return (
        settings.PANDECT_CASE_TRANSFER_ENABLED
        and bool(IDENTITY.fullmatch(settings.PANDECT_CASE_TRANSFER_IDENTITY_KEY))
        and filesystem_available()
        and tools_available()
    )


def upload_limit():
    return settings.PANDECT_CASE_TRANSFER_MAX_BYTES


def _verified(user_id, *, lock=False):
    accounts = get_user_model().objects.filter(pk=user_id, is_active=True)
    if lock:
        accounts = accounts.select_for_update()
    user = accounts.first()
    if user is None or not has_verified_email(user):
        raise PermissionDenied
    return user


def _authorize(actor, job=None):
    if not enabled():
        raise Http404
    if not actor.is_authenticated or not actor.is_active:
        raise PermissionDenied
    _verified(actor.pk)
    if job:
        _authorize_job_access(actor, job)


def _authorize_job_access(actor, job):
    if job.direction == Direction.EXPORT:
        get_case(actor, job.case_id, owner=True)
    if job.result_case_id:
        get_case(actor, job.result_case_id, owner=True)


def _get(actor, job_id, direction=None, *, lock=False, current=False):
    _authorize(actor)
    jobs = CaseTransfer.objects.filter(pk=job_id, actor=actor)
    if direction:
        jobs = jobs.filter(direction=direction)
    if lock:
        jobs = jobs.select_for_update()
    job = jobs.first()
    if job is None:
        raise Http404
    _authorize_job_access(actor, job)
    if current and job.expires_at <= timezone.now():
        raise TransferError("expired")
    return job


def get_job(actor, job_id, direction=None):
    return _get(actor, job_id, direction)


def recent_jobs(actor, direction, case=None):
    if not enabled() or not actor.is_active:
        return []
    _authorize(actor)
    return list(
        CaseTransfer.objects.filter(
            direction=direction, case=case, actor=actor, expires_at__gt=timezone.now()
        )
        .exclude(status=Status.CANCELLED)
        .order_by("-created_at")[:8]
    )


def receipt_for_case(actor, case):
    if (
        not actor.is_active
        or actor.pk != case.owner_id
        or not has_verified_email(actor)
    ):
        return None
    return CaseTransferReceipt.objects.filter(case=case, actor=actor).first()


def export_preview(case):
    from .transfer_graph import inventory

    summary, omissions = inventory(case)
    return {
        "case_id": str(case.pk),
        "name": case.name,
        "summary": summary,
        "omissions": omissions,
    }


def _reserve(actor, direction, **fields):
    reservation = upload_limit() * (4 if direction == Direction.IMPORT else 2)
    jobs = _lock_reservations()
    if jobs.filter(actor=actor, direction=direction).count() >= 2:
        raise TransferError("busy")
    _check_reservation(jobs, reservation)
    return CaseTransfer.objects.create(
        actor=actor,
        direction=direction,
        expires_at=timezone.now() + LIFETIME,
        reservation=reservation,
        **fields,
    )


def _lock_reservations():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [3270441882026314179])
    return CaseTransfer.objects.filter(reservation__gt=0)


def _check_reservation(jobs, additional):
    reserved = jobs.aggregate(total=Sum("reservation"))["total"] or 0
    if reserved + additional > settings.PANDECT_CASE_TRANSFER_STORAGE_BYTES:
        raise TransferError("busy")


@transaction.atomic
def reserve_large_transfer(job, metadata_limit):
    jobs = _lock_reservations()
    current = (
        jobs.select_for_update()
        .filter(pk=job.pk, generation=job.generation, status=job.status)
        .first()
    )
    if current is None or current.expires_at <= timezone.now():
        raise TransferError("state")
    reservation = upload_limit() * (4 if job.direction == Direction.IMPORT else 2)
    reservation += metadata_limit
    if reservation > settings.PANDECT_CASE_TRANSFER_STORAGE_BYTES:
        raise TransferError("staging_limit")
    if reservation > current.reservation:
        _check_reservation(jobs, reservation - current.reservation)
        current.reservation = reservation
        current.save(update_fields=("reservation",))


def _enqueue(job):
    from .transfer_tasks import run_case_transfer

    run_case_transfer.enqueue(str(job.pk))


def lock_transfer_target(case_id, *, using="default"):
    case_id = UUID(str(case_id))
    key = blake2s(case_id.bytes, digest_size=8, person=b"case-xfr").digest()
    with connections[using].cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            [int.from_bytes(key, "big", signed=True)],
        )


def check_transfer_target(job, case_id):
    lock_transfer_target(case_id)
    if CaseTransferDeletion.objects.filter(
        case_id=case_id, deleted_at__gte=job.created_at
    ).exists():
        raise TransferError("conflict")


def invalidate_case_transfers(case_id, *, using):
    """Fence older import attempts before deleting a case or its receipt."""
    lock_transfer_target(case_id, using=using)
    now = timezone.now()
    jobs = CaseTransfer.objects.using(using)
    if (
        settings.PANDECT_CASE_TRANSFER_ENABLED
        or jobs.filter(
            direction=Direction.IMPORT, expires_at__gt=now, reservation__gt=0
        ).exists()
    ):
        CaseTransferDeletion.objects.using(using).update_or_create(
            case_id=case_id, defaults={"deleted_at": now}
        )
    transfers = jobs.filter(
        Q(case_id=case_id)
        | Q(result_case_id=case_id)
        | Q(direction=Direction.IMPORT, manifest__case_id=str(case_id))
    )
    ids = list(transfers.filter(reservation__gt=0).values_list("pk", flat=True))
    transfers.update(status=Status.CANCELLED, expires_at=now, wrapped_code=b"")
    return ids


@sensitive_variables()
def start_export(actor, case, omissions):
    _authorize(actor)
    get_case(actor, case.pk, owner=True)
    code, recipient = generate_identity()
    with transaction.atomic():
        case = get_case(_verified(actor.pk), case.pk, owner=True, lock=True)
        preview = export_preview(case)
        if omissions != preview["omissions"]:
            raise TransferError("state")
        job = _reserve(
            actor,
            Direction.EXPORT,
            case=case,
            status=Status.QUEUED,
            recipient=recipient,
            manifest=preview,
            reviewed_omissions=omissions,
        )
        _enqueue(job)
    return job, code


@transaction.atomic
def start_import(actor):
    _authorize(actor)
    return _reserve(
        _verified(actor.pk), Direction.IMPORT, status=Status.AWAITING_UPLOAD
    )


@transaction.atomic
def claim_upload(actor, job_id, *, claimed_bytes):
    if (
        claimed_bytes is not None
        and claimed_bytes > upload_limit() + TRANSFER_MULTIPART_OVERHEAD
    ):
        raise TransferError("limit")
    job = _get(actor, job_id, Direction.IMPORT, lock=True, current=True)
    now = timezone.now()
    if job.status != Status.AWAITING_UPLOAD or not job.reservation:
        raise TransferError("state")
    if job.upload_until and job.upload_until > now:
        raise TransferError("busy")
    job.upload_token = uuid4()
    job.upload_until = now + UPLOAD_LEASE
    job.save(update_fields=("upload_token", "upload_until"))
    return job.upload_token


def check_upload(actor, job_id, token):
    job = _get(actor, job_id, Direction.IMPORT, current=True)
    if (
        not token
        or job.upload_token != token
        or job.status != Status.AWAITING_UPLOAD
        or job.upload_until is None
        or job.upload_until <= timezone.now()
    ):
        raise TransferError("state")
    return job


def release_upload(job_id, token):
    if token:
        CaseTransfer.objects.filter(pk=job_id, upload_token=token).update(
            upload_token=None, upload_until=None
        )


def accept_upload(actor, job_id, upload, token):
    size = upload.size
    if not 1 <= size <= upload_limit():
        raise TransferError("limit")
    with exclusive_writer(job_id):
        check_upload(actor, job_id, token)
        target = workspace(job_id, token) / "encrypted"
        # Stale unfinalized upload directories can only belong to this attempt.
        from .transfer_storage import clear_workspace

        clear_workspace(job_id)
        written = 0
        try:
            with write_new(target) as destination:
                for chunk in upload.chunks():
                    written += len(chunk)
                    if written > size:
                        raise TransferError("limit")
                    destination.write(chunk)
            if written != size:
                raise TransferError("invalid")
            with transaction.atomic():
                job = _get(actor, job_id, Direction.IMPORT, lock=True, current=True)
                if job.upload_token != token or job.status != Status.AWAITING_UPLOAD:
                    raise TransferError("state")
                job.status = Status.AWAITING_CODE
                job.input_generation = token
                job.bytes = written
                job.error = ""
                job.save(update_fields=("status", "input_generation", "bytes", "error"))
        except OSError as exc:
            raise TransferError("storage") from exc
    return job


@sensitive_variables()
def unlock(actor, job_id, code):
    job = _get(actor, job_id, Direction.IMPORT, current=True)
    if job.status != Status.AWAITING_CODE:
        raise TransferError("state")
    wrapped = wrap_identity(
        code.strip(), settings.PANDECT_CASE_TRANSFER_IDENTITY_KEY, job_id
    )
    with transaction.atomic():
        job = _get(actor, job_id, Direction.IMPORT, lock=True, current=True)
        if job.status != Status.AWAITING_CODE:
            raise TransferError("state")
        job.wrapped_code = wrapped
        job.status = Status.QUEUED
        job.error = ""
        job.save(update_fields=("wrapped_code", "status", "error"))
        _enqueue(job)
    return job


@transaction.atomic
def confirm_import(actor, job_id, digest, name):
    job = _get(actor, job_id, Direction.IMPORT, lock=True, current=True)
    if job.digest != digest or not digest:
        raise TransferError("state")
    if job.status in (Status.COMPLETE, Status.PUBLISHING):
        return job
    if job.status != Status.READY:
        raise TransferError("state")
    name = name.strip()
    if not name or len(name) > 255 or "\x00" in name:
        raise TransferError("invalid")
    job.name = name
    job.status = Status.PUBLISHING
    job.generation = None
    job.save(update_fields=("name", "status", "generation"))
    _enqueue(job)
    return job


@transaction.atomic
def acknowledge_export(actor, job_id, digest):
    job = _get(actor, job_id, Direction.EXPORT, lock=True, current=True)
    if job.status != Status.READY or not digest or job.digest != digest:
        raise TransferError("state")
    job.reviewed_omissions = job.manifest["omissions"]
    job.save(update_fields=("reviewed_omissions",))
    return job


@transaction.atomic
def cancel(actor, job_id):
    job = _get(actor, job_id, lock=True)
    if job.status == Status.COMPLETE:
        raise TransferError("state")
    job.status = Status.CANCELLED
    job.wrapped_code = b""
    job.expires_at = timezone.now()
    job.save(update_fields=("status", "wrapped_code", "expires_at"))
    from .transfer_tasks import clean_case_transfer

    clean_case_transfer.enqueue(str(job.pk))
    return job


def download(actor, job_id):
    job = _get(actor, job_id, Direction.EXPORT, current=True)
    if job.status != Status.READY or job.omissions_changed or not job.generation:
        raise TransferError("state")
    try:
        return (workspace(job.pk, job.generation) / "encrypted").open("rb")
    except OSError as exc:
        raise TransferError("storage") from exc


def retry_transfer(actor, job_id):
    _get(actor, job_id, current=True)
    with exclusive_writer(job_id), transaction.atomic():
        job = _get(actor, job_id, lock=True, current=True)
        if not job.generation or job.status not in (Status.RUNNING, Status.PUBLISHING):
            raise TransferError("state")
        job.status = Status.PUBLISHING if job.name else Status.QUEUED
        job.generation = None
        job.save(update_fields=("status", "generation"))
        _enqueue(job)
        return job
