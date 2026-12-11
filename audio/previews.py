"""Private recording inspection shared by readers and playback."""

import os
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from threading import BoundedSemaphore, Lock
from time import monotonic

from django.core.files.storage import FileSystemStorage

from core.analysis.errors import AnalysisError
from core.parsers import PREVIEW_BUSY_MESSAGE, preview_slot, run_parser
from core.r2_storage import PrivateR2Storage
from core.storage import open_private_file, private_file, verify_open_file_contents

_r2_recording_slots = BoundedSemaphore(4)
# Stored only in this web process. Local entries contain metadata alone. Each
# remote entry retains a read-only descriptor to an already unlinked spool.
_MAX_ENTRIES = 4
_MAX_SPOOL = 64 * 1024 * 1024
_REUSE_SECONDS = 300
_verified = OrderedDict()
_cache_lock = Lock()


def file_version(original):
    stat = os.fstat(original.fileno())
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _cached(key, cleanup):
    with _cache_lock:
        now = monotonic()
        for entry, (deadline, _, spool) in list(_verified.items()):
            if deadline <= now:
                del _verified[entry]
                if spool:
                    spool.close()
        if key not in _verified:
            return None, None
        _verified.move_to_end(key)
        _, parsed, spool = _verified[key]
        # Streams can outlive an eviction. Playback uses positional reads so
        # concurrent listeners never change one another's seek position.
        if spool:
            spool = cleanup.enter_context(os.fdopen(os.dup(spool.fileno()), "rb"))
        return parsed, spool


def _remember(key, parsed, original):
    with _cache_lock:
        if key in _verified:  # Another request verified this version concurrently.
            return
        spool = os.fdopen(os.dup(original.fileno()), "rb") if original else None
        if len(_verified) >= _MAX_ENTRIES:
            _, (_, _, evicted) = _verified.popitem(last=False)
            if evicted:
                evicted.close()
        _verified[key] = monotonic() + _REUSE_SECONDS, parsed, spool


def _verified_recording(record, case_id, checksum, cleanup):
    retained = private_file(record, case_id)
    storage = retained.storage
    remote = isinstance(storage, PrivateR2Storage)
    original = None
    version = None
    if remote:
        if not _r2_recording_slots.acquire(blocking=False):
            raise AnalysisError("preview_busy")
        cleanup.callback(_r2_recording_slots.release)
        if record.byte_size <= _MAX_SPOOL:
            version = storage.object_version(retained.name)
    else:
        original = cleanup.enter_context(open_private_file(record, case_id))
        if isinstance(storage, FileSystemStorage):
            version = file_version(original)
    key = (case_id, record.pk, retained.name, record.byte_size, checksum, version)
    if version is not None:
        parsed, spool = _cached(key, cleanup)
        if parsed:
            return spool or original, parsed, file_version(spool) if remote else version

    if remote:
        original = cleanup.enter_context(open_private_file(record, case_id))
    playback_version = version if version and not remote else file_version(original)
    verify_open_file_contents(original, record.byte_size, checksum)
    original.seek(0)
    parsed = run_parser("audio_preview", original)
    if parsed.get("status") != "complete":
        raise AnalysisError(parsed.get("reason", "unsupported_audio_format"))
    if version is not None:
        current = (
            storage.object_version(retained.name) if remote else file_version(original)
        )
        if current != version:
            raise AnalysisError("source_changed")
        _remember(key, parsed, original if remote else None)
    return original, parsed, playback_version


@contextmanager
def inspect_recording(item, *, actor_id, attachment=None):
    record = attachment if attachment is not None else item
    if not record.file:
        raise AnalysisError("retained_file_required")
    checksum = attachment.audio_sha256 if attachment is not None else item.sha256
    with ExitStack() as cleanup:
        with preview_slot(actor_id, item.case_id):
            try:
                original, parsed, playback_version = _verified_recording(
                    record, item.case_id, checksum, cleanup
                )
            except OSError:
                raise AnalysisError("source_unavailable") from None
        yield original, checksum, parsed, playback_version


def playback_message(error):
    if error.code == "preview_busy":
        return PREVIEW_BUSY_MESSAGE
    if error.code in {"source_changed", "source_unavailable"}:
        return "The retained recording is unavailable or its checksum has changed."
    return "This recording cannot be played in the reader."
