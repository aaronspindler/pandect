"""Original-file cleanup shared by saves, imports, and committed deletions."""

import hashlib
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import PurePosixPath
from stat import S_ISREG
from time import monotonic
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger("core.storage")
_staged_uploads = ContextVar("pandect_staged_uploads", default=())


def _log_file_operation(level, event, record):
    logger.log(
        level,
        "event=%s target=%s case_id=%s",
        event,
        f"{record._meta.object_name}/{record.pk}" if record is not None else "-",
        record.case_id if record is not None else "-",
    )


def delete_original(storage, name, *, record=None):
    try:
        storage.delete(name)
    except FileNotFoundError:
        pass  # A retry can follow a crash after the storage operation succeeded.
    except Exception:
        _log_file_operation(logging.ERROR, "file_cleanup_failed", record)
        return False
    return True


@contextmanager
def new_file_save(original, *, using):
    """Remove a newly written file when its model save fails and rolls back.

    A later rollback of a caller's outer transaction remains that caller's
    responsibility. A commit failure has an uncertain outcome, so retain its file.
    """
    if not original or original._committed:
        yield
        return
    save_finished = False
    try:
        with transaction.atomic(using=using):
            yield
            save_finished = True
        if original._committed:
            _log_file_operation(logging.INFO, "original_written", original.instance)
    except Exception:
        if not save_finished and original._committed:
            delete_original(original.storage, original.name, record=original.instance)
        raise


@contextmanager
def retain_uploaded_originals():
    """Remove new upload files when a later write rolls back their transaction."""
    originals = []
    save_finished = False
    try:
        with transaction.atomic():
            yield originals
            # Once the body finishes, a failed commit acknowledgement may be ambiguous.
            save_finished = True
    except Exception:
        if not save_finished:
            for original in originals:
                delete_original(
                    original.storage, original.name, record=original.instance
                )
        raise


def original_upload_path(instance, filename):
    """Keep user filenames out of private, case-scoped storage keys."""
    return (
        f"evidence/cases/{instance.case_id}/{instance._meta.model_name}/{uuid4().hex}"
    )


def case_storage_key(name, case_id, *, model_name=None):
    """Check the generated case namespace before resolving a retained key."""
    if not name or case_id is None or "\\" in name or "\x00" in name:
        return False
    path = PurePosixPath(name)
    return (
        path.as_posix() == name
        and len(path.parts) == 5
        and path.parts[:3] == ("evidence", "cases", str(case_id))
        and ".." not in path.parts
        and (model_name is None or path.parts[3] == model_name)
    )


def private_file(record, case_id):
    """Return a retained file only when both its row and key belong to the case."""
    if record.case_id != case_id or not case_storage_key(
        record.file.name, case_id, model_name=record._meta.model_name
    ):
        raise FileNotFoundError("The retained file is unavailable.")
    return record.file


class MissingOriginal(Exception):
    """A strict storage check confirmed that the original is absent."""


def original_exists(original, *, strict=False):
    """Keep inconclusive storage probes distinct from confirmed missing files."""
    storage, name = original.storage, original.name
    try:
        if storage.exists(name):
            return True
        if strict and isinstance(storage, FileSystemStorage):
            # FileSystemStorage.exists uses lexists, which also returns False
            # for permission and I/O errors. Confirm absence with a real stat.
            storage.size(name)
            return True
    except FileNotFoundError:
        pass
    except OSError:
        if strict:
            raise
    if strict:
        raise MissingOriginal
    return False


def open_private_file(record, case_id, *, deadline=None):
    try:
        original = private_file(record, case_id)
        if deadline is not None:
            from core.r2_storage import PrivateR2Storage

            if isinstance(original.storage, PrivateR2Storage):
                return original.storage.open_bounded(
                    original.name, record.byte_size, deadline
                )
        return original.storage.open(original.name, "rb")
    except OSError:
        _log_file_operation(logging.WARNING, "original_open_failed", record)
        raise


def verify_file_contents(record, case_id, *, checksum=None, deadline=None):
    """Verify an original in bounded chunks without decoding or retaining it."""
    from core.analysis.errors import AnalysisError

    if deadline is not None and monotonic() >= deadline:
        raise AnalysisError("preview_busy")
    try:
        with open_private_file(record, case_id, deadline=deadline) as original:
            verify_open_file_contents(
                original,
                record.byte_size,
                record.sha256 if checksum is None else checksum,
                deadline=deadline,
            )
    except OSError as error:
        if deadline is not None and monotonic() >= deadline:
            raise AnalysisError("preview_busy") from error
        raise AnalysisError("source_unavailable") from error


def verify_open_file_contents(original, size, checksum, *, deadline=None):
    """Check the bytes of an open original before serving or processing it."""
    from core.analysis.errors import AnalysisError

    digest = hashlib.sha256()
    remaining = size
    while True:
        chunk = original.read(min(remaining + 1, 64 * 1024))
        if deadline is not None and monotonic() >= deadline:
            raise AnalysisError("preview_busy")
        if not chunk:
            break
        remaining -= len(chunk)
        if remaining < 0:
            raise AnalysisError("source_changed")
        digest.update(chunk)
    if remaining or digest.hexdigest() != checksum:
        raise AnalysisError("source_changed")


def local_source_path(source):
    try:
        return private_file(source.item, source.item.case_id).path
    except NotImplementedError:
        return None


def file_identity(original, path):
    """Identify an open file only when it is the original at the storage path."""
    if path is None:
        return None
    try:
        stat = os.fstat(original.fileno())
        path_stat = os.stat(path)
    except AttributeError, OSError, ValueError:
        return None
    if S_ISREG(stat.st_mode) and os.path.samestat(stat, path_stat):
        fields = (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )
        return hashlib.sha256(canonical_bytes(fields)).hexdigest()
    return None


def storage_identity(source):
    from core.analysis.errors import AnalysisError

    try:
        path = local_source_path(source)
        if path is None:
            return None
        with private_file(source.item, source.item.case_id).open("rb") as original:
            return file_identity(original, path)
    except (OSError, ValueError) as error:
        raise AnalysisError("source_unavailable") from error


def _measure_file(content):
    position = content.tell()
    digest = hashlib.sha256()
    byte_size = 0
    try:
        content.seek(0)
        while chunk := content.read(64 * 1024):
            digest.update(chunk)
            byte_size += len(chunk)
    finally:
        content.seek(position)
    return digest.hexdigest(), byte_size


@contextmanager
def staged_file_upload(upload, *, limit):
    """Measure a request-owned upload once, before taking its case write lock."""
    if not isinstance(upload, UploadedFile) or not 0 < upload.size <= limit:
        yield None
        return
    measured = _measure_file(upload)
    token = _staged_uploads.set((*_staged_uploads.get(), (upload, measured)))
    try:
        yield measured
    finally:
        _staged_uploads.reset(token)


def file_integrity(original, declared_content_type=""):
    """Inspect a new file without changing its position or trusting metadata."""
    if not original or original._committed:
        raise ValidationError({"file": "Supply a new named file, not a storage path."})
    content = original.file
    staged = next(
        (value for upload, value in _staged_uploads.get() if upload is content), None
    )
    checksum, byte_size = staged if staged is not None else _measure_file(content)
    if not byte_size:
        raise ValidationError({"file": "The original file cannot be empty."})
    return {
        "sha256": checksum,
        "byte_size": byte_size,
        "original_filename": original.name.replace("\\", "/").rsplit("/", 1)[-1],
        "declared_content_type": (
            getattr(content, "content_type", None) or declared_content_type or ""
        ),
    }


def canonical_bytes(data):
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def schedule_original_deletion(sender, instance, using, **kwargs):
    if instance.file:
        from core.models import PendingFileDeletion

        if not case_storage_key(
            instance.file.name, instance.case_id, model_name=sender._meta.model_name
        ):
            raise ValidationError("The retained file has an inconsistent storage key.")
        pending = PendingFileDeletion.objects.using(using).create(
            case_id=instance.case_id,
            storage_key=instance.file.name,
        )
        transaction.on_commit(
            partial(complete_file_deletion, pending, using, instance.file.storage),
            using=using,
            robust=True,
        )


def complete_file_deletion(pending, using, storage=default_storage):
    if not case_storage_key(pending.storage_key, pending.case_id):
        _log_file_operation(logging.WARNING, "file_cleanup_requires_review", pending)
    elif delete_original(storage, pending.storage_key, record=pending):
        pending_id = pending.pk
        pending.delete(using=using)
        logger.info(
            "event=file_cleanup_completed target=PendingFileDeletion/%s case_id=%s",
            pending_id,
            pending.case_id,
        )
        return True
    type(pending).objects.using(using).filter(pk=pending.pk).update(
        last_attempted_at=timezone.now()
    )
    return False
