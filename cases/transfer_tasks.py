"""Prepare, verify, and atomically publish case transfers."""

import hashlib
import json
import logging
from collections import defaultdict
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import timedelta
from functools import partial
from itertools import batched
from uuid import UUID, uuid4

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, models, transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from core.task_delivery import task

from . import transfer_graph, transfer_publication, transfer_validation
from .deletion import maintenance_worker_slot
from .models import Case, CaseTransfer, CaseTransferReceipt
from .permissions import get_case
from .transfer import (
    _authorize,
    _verified,
    check_transfer_target,
    reserve_transfer_space,
    upload_limit,
)
from .transfer_archive import (
    MAX_MANIFEST,
    TransferError,
    _manifest_bytes,
    copy_verified,
    decrypted_package,
    read_manifest,
    unwrap_identity,
    write_package,
)
from .transfer_large_archive import (
    LARGE_MAGIC,
    MAX_LARGE_METADATA,
    read_large_manifest,
    stage_large_manifest,
    write_large_package,
)
from .transfer_large_records import DiskRecords
from .transfer_records import GraphError
from .transfer_storage import (
    clear_workspace,
    exclusive_writer,
    original_path,
    remove_disposed_lock,
    workspace,
    write_new,
)

logger = logging.getLogger("core.background.transfer")
Direction = CaseTransfer.Direction
Status = CaseTransfer.Status


def _log_outcome(job_id, status, error_code="-"):
    transaction.on_commit(
        partial(
            logger.info if error_code == "-" else logger.warning,
            "Case transfer event=outcome target=CaseTransfer/%s "
            "status=%s error_code=%s",
            job_id,
            status,
            error_code,
        )
    )


def _authorize_job(job, *, lock=False):
    if job.expires_at <= timezone.now():
        raise TransferError("expired")
    actor = _verified(job.actor_id, lock=lock)
    _authorize(actor, job)
    return actor


@transaction.atomic
def _claim(job_id):
    job = CaseTransfer.objects.select_for_update().filter(pk=job_id).first()
    if (
        not job
        or job.status not in (Status.QUEUED, Status.PUBLISHING)
        or job.generation
    ):
        return None
    if job.expires_at <= timezone.now():
        return None
    job.generation = uuid4()
    if job.status == Status.QUEUED:
        job.status = Status.RUNNING
    job.save(update_fields=("generation", "status"))
    return job


def _current(job, *, lock=False):
    jobs = CaseTransfer.objects.filter(
        pk=job.pk, generation=job.generation, status=job.status
    )
    if lock:
        jobs = jobs.select_for_update()
    current = jobs.first()
    if current is None:
        raise TransferError("state")
    return current


def _summary(manifest):
    graph = manifest["graph"]
    return {
        "case_id": graph["case_id"],
        "name": graph["name"],
        "summary": graph["summary"],
        "omissions": graph["omissions"],
        "snapshot_at": manifest["snapshot_at"],
        "revision": manifest["revision"],
    }


def _capture_export(job, records=None):
    # This transaction captures metadata only. Immutable blobs are subsequently
    # streamed and checked against the captured descriptors.
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        current = _current(job)
        actor = _authorize_job(current)
        case = get_case(actor, current.case_id, owner=True)
        captured_at = timezone.now().isoformat()
        graph, files = transfer_graph.capture(case, records=records)
    manifest = {
        "snapshot_at": captured_at,
        "revision": settings.APP_COMMIT_SHA,
        "graph": graph,
    }
    return manifest, files


def _large_metadata_limit():
    return min(MAX_LARGE_METADATA, 4 * upload_limit())


@contextmanager
def _large_records(directory, metadata_limit):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with DiskRecords.open(metadata_limit, directory=directory) as records:
        yield records


def _package_digest(path):
    with path.open("rb") as package:
        return hashlib.file_digest(package, "sha256").hexdigest()


def _require_package_trust(actor_id, digest):
    if digest and (
        digest in settings.PANDECT_CASE_TRANSFER_TRUSTED_SHA256
        or CaseTransfer.objects.filter(
            actor_id=actor_id,
            case__owner_id=actor_id,
            direction=Direction.EXPORT,
            status=Status.READY,
            package_sha256=digest,
            expires_at__gt=timezone.now(),
        ).exists()
    ):
        return
    raise TransferError("untrusted")


def _export(job):
    def open_original(descriptor):
        return original_path(descriptor["key"], job.case_id, descriptor["model"]).open(
            "rb"
        )

    clear_workspace(job.pk)
    # The package limit may have increased since the attempt was queued.
    reserve_transfer_space(job)
    target = workspace(job.pk, job.generation) / "encrypted"
    try:
        manifest, files = _capture_export(job)
        with write_new(target) as output:
            write_package(
                output, job.recipient, manifest, files, open_original, upload_limit()
            )
            size = output.tell()
        digest = hashlib.sha256(_manifest_bytes(manifest)).hexdigest()
    except TransferError as error:
        if error.code not in {"metadata_limit", "record_limit", "limit"}:
            raise
        target.unlink(missing_ok=True)
        metadata_limit = _large_metadata_limit()
        reserve_transfer_space(job, metadata_limit)
        with _large_records(target.parent, metadata_limit) as records:
            manifest, files = _capture_export(job, records)
            with write_new(target) as output:
                digest = write_large_package(
                    output,
                    job.recipient,
                    manifest,
                    files,
                    open_original,
                    upload_limit(),
                    metadata_limit,
                )
                size = output.tell()
    package_sha256 = _package_digest(target)
    with transaction.atomic():
        current = _current(job, lock=True)
        _authorize_job(current)
        current.bytes = size
        current.reservation = size
        current.manifest = _summary(manifest)
        current.digest = digest
        current.package_sha256 = package_sha256
        current.status = Status.READY
        current.save(
            update_fields=(
                "bytes",
                "reservation",
                "manifest",
                "digest",
                "package_sha256",
                "status",
            )
        )
        _log_outcome(current.pk, Status.READY)


@sensitive_variables()
def _verify_import(job):
    _authorize_job(_current(job))
    source_path = workspace(job.pk, job.input_generation) / "encrypted"
    target = workspace(job.pk, job.generation)
    clear_workspace(job.pk, keep=(job.input_generation,))
    with ExitStack() as stack, source_path.open("rb") as encrypted:
        if encrypted.seek(0, 2) != job.bytes or not 1 <= job.bytes <= upload_limit():
            raise TransferError("limit")
        encrypted.seek(0)
        package_sha256 = hashlib.file_digest(encrypted, "sha256").hexdigest()
        _require_package_trust(job.actor_id, package_sha256)
        encrypted.seek(0)
        identity = unwrap_identity(
            job.wrapped_code, settings.PANDECT_CASE_TRANSFER_IDENTITY_KEY, job.pk
        )
        with decrypted_package(encrypted, identity, upload_limit()) as source:
            large = source.read(len(LARGE_MAGIC)) == LARGE_MAGIC
            source.seek(0)
            if large:
                metadata_limit = _large_metadata_limit()
                reserve_transfer_space(job, metadata_limit)
                records = stack.enter_context(_large_records(target, metadata_limit))
                with write_new(target / "manifest") as output:
                    stage_large_manifest(source, output, upload_limit())
                with (target / "manifest").open("rb") as staged_manifest:
                    manifest, digest = read_large_manifest(
                        staged_manifest, records, metadata_limit
                    )
            else:
                manifest, digest = read_manifest(source)
            graph = transfer_validation.validate(manifest["graph"])
            files = graph["files"]
            if sum(row["size"] for row in files) > upload_limit():
                raise TransferError("limit")
            staged = {}
            for index, descriptor in enumerate(files):
                path = target / str(index)
                with write_new(path) as output:
                    copy_verified(source, output, descriptor)
                staged[descriptor["id"]] = path
            if source.read(1):
                raise TransferError("invalid")
        transfer_validation.validate_files(
            graph, lambda file_id: staged[file_id].open("rb")
        )
        if not large:
            with write_new(target / "manifest") as output:
                output.write(_manifest_bytes(manifest))
    with transaction.atomic():
        check_transfer_target(job, graph["case_id"])
        current = _current(job, lock=True)
        _authorize_job(current)
        current.verify_generation = job.generation
        current.manifest = _summary(manifest)
        current.digest = digest
        current.package_sha256 = package_sha256
        current.wrapped_code = b""
        current.status = Status.READY
        current.error = ""
        current.save(
            update_fields=(
                "verify_generation",
                "manifest",
                "digest",
                "package_sha256",
                "wrapped_code",
                "status",
                "error",
            )
        )
        _log_outcome(current.pk, Status.READY)
    clear_workspace(job.pk, keep=(job.generation,))


def _referenced_keys(keys, case_id):
    by_model = defaultdict(list)
    for key in keys:
        by_model[key.split("/")[-2]].append(key)
    retained = set()
    for model in apps.get_models():
        candidates = by_model.get(model._meta.model_name)
        if candidates is None:
            continue
        for field in model._meta.concrete_fields:
            if not isinstance(field, models.FileField):
                continue
            for batch in batched(candidates, 500, strict=False):
                retained.update(
                    model._base_manager.filter(
                        case_id=case_id, **{f"{field.name}__in": batch}
                    ).values_list(field.name, flat=True)
                )
    return retained


def _clear_final_keys(job):
    if not job.final_keys:
        return
    case_id = UUID(job.manifest["case_id"])
    targets = {key: original_path(key, case_id) for key in job.final_keys}
    retained = _referenced_keys(targets, case_id)
    for key, target in targets.items():
        if key not in retained:
            target.unlink(missing_ok=True)
    with transaction.atomic():
        current = CaseTransfer.objects.select_for_update().get(pk=job.pk)
        if current.final_keys != job.final_keys:
            raise TransferError("state")
        current.final_keys = []
        current.save(update_fields=("final_keys",))


def _existing_receipt(job):
    return CaseTransferReceipt.objects.filter(
        actor_id=job.actor_id, digest=job.digest, case_id=job.manifest["case_id"]
    ).first()


def _complete(job, case_id):
    job.result_case_id = case_id
    job.status = Status.COMPLETE
    job.wrapped_code = b""
    job.error = ""
    job.save(
        update_fields=(
            "result_case_id",
            "status",
            "wrapped_code",
            "error",
            "final_keys",
        )
    )
    _log_outcome(job.pk, Status.COMPLETE)


def _finish_existing(job):
    with transaction.atomic():
        check_transfer_target(job, job.manifest["case_id"])
        current = _current(job, lock=True)
        actor = _authorize_job(current, lock=True)
        receipt = _existing_receipt(current)
        if receipt is None:
            return False
        get_case(actor, receipt.case_id, owner=True)
        _complete(current, receipt.case_id)
        return True


def _publish(job):
    _authorize_job(_current(job))
    _require_package_trust(job.actor_id, job.package_sha256)
    _clear_final_keys(job)
    if _finish_existing(job):
        return
    if Case.objects.filter(pk=job.manifest["case_id"]).exists():
        raise TransferError("conflict")
    verified = workspace(job.pk, job.verify_generation)
    with ExitStack() as stack, (verified / "manifest").open("rb") as source:
        large = source.read(len(LARGE_MAGIC)) == LARGE_MAGIC
        source.seek(0)
        if large:
            metadata_limit = _large_metadata_limit()
            reserve_transfer_space(job, metadata_limit)
            records = stack.enter_context(_large_records(verified, metadata_limit))
            manifest, _digest = read_large_manifest(
                source, records, metadata_limit, expected_digest=job.digest
            )
        else:
            raw = source.read(MAX_MANIFEST + 1)
            if len(raw) > MAX_MANIFEST:
                raise TransferError("metadata_limit")
            if hashlib.sha256(raw).hexdigest() != job.digest:
                raise TransferError("invalid")
            manifest = json.loads(raw)
        _publish_manifest(job, manifest, verified)


def _publish_manifest(job, manifest, verified):
    # These exact bytes were validated before review. Insert revalidates the
    # graph in the publication transaction.
    graph = manifest["graph"]
    case_id = UUID(graph["case_id"])
    files = {
        row["id"]: f"evidence/cases/{case_id}/{row['model']}/{uuid4().hex}"
        for row in graph["files"]
    }
    with transaction.atomic():
        current = _current(job, lock=True)
        _authorize_job(current)
        current.final_keys = list(files.values())
        current.save(update_fields=("final_keys",))
    for index, row in enumerate(graph["files"]):
        key = files[row["id"]]
        with (
            (verified / str(index)).open("rb") as source,
            write_new(original_path(key, case_id, row["model"])) as output,
        ):
            copy_verified(source, output, row)
            if source.read(1):
                raise TransferError("invalid")
    try:
        with transaction.atomic():
            check_transfer_target(job, case_id)
            current = _current(job, lock=True)
            actor = _authorize_job(current, lock=True)
            _require_package_trust(actor.pk, current.package_sha256)
            case = transfer_publication.insert(graph, actor, job.name, files)
            CaseTransferReceipt.objects.create(
                case=case,
                actor=actor,
                digest=job.digest,
                manifest=current.manifest,
                snapshot_at=parse_datetime(manifest["snapshot_at"]),
            )
            current.final_keys = []
            _complete(current, case.pk)
    except IntegrityError as exc:
        if not _finish_existing(job):
            raise TransferError("conflict") from exc


def _dispose(job):
    _clear_final_keys(job)
    clear_workspace(job.pk)
    CaseTransfer.objects.filter(pk=job.pk).update(
        reservation=0, wrapped_code=b"", upload_until=None, upload_token=None
    )


def _failure(job, code):
    retry_code = (
        job.direction == Direction.IMPORT
        and job.status == Status.RUNNING
        and code == "key"
    )
    next_status = Status.AWAITING_CODE if retry_code else Status.FAILED
    updated = CaseTransfer.objects.filter(
        pk=job.pk, generation=job.generation, status=job.status
    ).update(status=next_status, error=code, generation=None, wrapped_code=b"")
    if updated:
        _log_outcome(job.pk, next_status, code)
    current = CaseTransfer.objects.filter(pk=job.pk).first()
    if current and (current.status == Status.CANCELLED or (updated and not retry_code)):
        _dispose(current)


@task(queue_name="analysis", log_target=("CaseTransfer", "job_id"))
def run_case_transfer(job_id):
    job_id = UUID(job_id)
    current = CaseTransfer.objects.filter(
        pk=job_id,
        status__in=(Status.QUEUED, Status.PUBLISHING),
        generation__isnull=True,
        expires_at__gt=timezone.now(),
    )
    direction = current.values_list("direction", flat=True).first()
    if direction is None:
        return
    slot = (
        maintenance_worker_slot()
        if direction == Direction.IMPORT
        else nullcontext(True)
    )
    with slot as acquired:
        if acquired:
            _run_case_transfer(job_id)
        elif current.exists():
            run_case_transfer.using(
                run_after=timezone.now() + timedelta(minutes=2)
            ).enqueue(str(job_id))


def _run_case_transfer(job_id):
    try:
        with exclusive_writer(job_id, wait=True):
            job = _claim(job_id)
            if not job:
                return
            try:
                if job.direction == Direction.EXPORT:
                    _export(job)
                elif job.status == Status.PUBLISHING:
                    _publish(job)
                    _dispose(CaseTransfer.objects.get(pk=job.pk))
                else:
                    _verify_import(job)
            except TransferError as error:
                _failure(job, error.code)
            except Http404, PermissionDenied:
                _failure(job, "state")
            except GraphError, ValidationError, ValueError:
                _failure(job, "invalid")
            except OSError:
                _failure(
                    job, "source" if job.direction == Direction.EXPORT else "storage"
                )
            except Exception as error:
                # The database might have committed before the response failed.
                # Leave the durable ledger for explicit retry or cleanup.
                name = type(error).__name__
                logger.error(
                    "Case transfer event=interrupted target=CaseTransfer/%s "
                    "exception_type=%s",
                    job.pk,
                    name[:80] if name.isidentifier() else "Exception",
                )
                raise TransferError("storage") from None
    except TransferError as error:
        if error.code != "busy":
            raise
    except OSError:
        # Opening the shared writer lock can fail before an attempt is claimed.
        updated = CaseTransfer.objects.filter(
            pk=job_id,
            status__in=(Status.QUEUED, Status.PUBLISHING),
            generation__isnull=True,
        ).update(status=Status.FAILED, error="storage", wrapped_code=b"")
        if updated:
            _log_outcome(job_id, Status.FAILED, "storage")


def disposable_transfers():
    return CaseTransfer.objects.filter(
        Q(expires_at__lte=timezone.now())
        | Q(actor__isnull=True)
        | Q(actor__is_active=False)
        | Q(direction=Direction.EXPORT, case__isnull=True)
        | Q(
            status__in=(Status.CANCELLED, Status.COMPLETE, Status.FAILED),
            reservation__gt=0,
        )
    )


def dispose_transfer(job_id):
    if not disposable_transfers().filter(pk=job_id).exists():
        return False
    try:
        with exclusive_writer(job_id):
            job = disposable_transfers().filter(pk=job_id).first()
            if job is None:
                if not CaseTransfer.objects.filter(pk=job_id).exists():
                    remove_disposed_lock(job_id)
                return False
            _dispose(job)
            if (
                job.expires_at <= timezone.now()
                or job.actor_id is None
                or not job.actor.is_active
                or (job.direction == Direction.EXPORT and job.case_id is None)
            ):
                job.delete()
                remove_disposed_lock(job_id)
            return True
    except TransferError as error:
        if error.code != "busy":
            raise
    return False


@task(log_target=("CaseTransfer", "job_id"))
def clean_case_transfer(job_id, retries=0):
    if (
        not dispose_transfer(UUID(job_id))
        and retries < 6
        and disposable_transfers().filter(pk=job_id).exists()
    ):
        clean_case_transfer.using(
            run_after=timezone.now() + timedelta(minutes=10)
        ).enqueue(job_id, retries + 1)
