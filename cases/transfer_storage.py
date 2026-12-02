"""Exclusive transfer files and locks on Pandect's shared private filesystem."""

import fcntl
import os
import shutil
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from django.core.files.storage import FileSystemStorage, default_storage

from core.storage import case_storage_key

from .transfer_archive import TransferError


def filesystem_available():
    return default_storage.__class__ is FileSystemStorage


def _root():
    if not filesystem_available():
        raise TransferError("disabled")
    return Path(default_storage.location) / "case-transfers"


def _private_child(root, identifier):
    name = str(identifier)
    try:
        canonical = str(UUID(name))
    except ValueError:
        raise TransferError("invalid") from None
    if name != canonical:
        raise TransferError("invalid")
    prefix = os.path.realpath(root) + os.sep
    child = os.path.join(prefix, canonical)
    resolved = os.path.realpath(child)
    if not resolved.startswith(prefix) or resolved != child:
        raise TransferError("invalid")
    return Path(resolved)


def workspace(job_id, generation=None):
    root = _private_child(_root(), job_id)
    return root if generation is None else _private_child(root, generation)


def clear_workspace(job_id, *, keep=()):
    directory = workspace(job_id)
    if not directory.exists():
        return
    if not keep:
        shutil.rmtree(directory)
        return
    retained = {str(generation) for generation in keep}
    for child in directory.iterdir():
        if child.name not in retained:
            shutil.rmtree(child)


@contextmanager
def exclusive_writer(job_id, *, wait=False):
    path = _lock_path(job_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise TransferError("busy") from exc
        yield


def _lock_path(job_id):
    return _private_child(_root() / ".locks", job_id)


def remove_disposed_lock(job_id):
    # Call only after deleting the job row. A waiter on the old inode will
    # find no job to claim. Keep the inode stable for every live attempt.
    _lock_path(job_id).unlink(missing_ok=True)


@contextmanager
def write_new(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as file:
        yield file
        file.flush()
        os.fsync(file.fileno())


@contextmanager
def append_upload(path, offset):
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+b") as file:
        if os.fstat(fd).st_size < offset:
            raise TransferError("storage")
        # A terminated request may have written bytes before its DB commit.
        file.truncate(offset)
        file.seek(offset)
        yield file
        file.flush()
        os.fsync(fd)


def original_path(key, case_id, model=None):
    if not case_storage_key(key, case_id, model_name=model):
        raise TransferError("invalid")
    return Path(default_storage.path(key))
