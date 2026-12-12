"""Private recording inspection shared by readers and playback."""

from contextlib import ExitStack, contextmanager
from os import SEEK_END
from threading import BoundedSemaphore

from core.analysis.errors import AnalysisError
from core.parsers import PREVIEW_BUSY_MESSAGE, preview_slot, run_parser
from core.r2_storage import PrivateR2Storage
from core.storage import open_private_file, verify_open_file_contents

_r2_recording_slots = BoundedSemaphore(4)


@contextmanager
def inspect_recording(item, *, actor_id, attachment=None):
    record = attachment if attachment is not None else item
    if not record.file:
        raise AnalysisError("retained_file_required")
    checksum = attachment.audio_sha256 if attachment is not None else item.sha256
    with ExitStack() as cleanup:
        with preview_slot(actor_id, item.case_id):
            if isinstance(record.file.storage, PrivateR2Storage):
                if not _r2_recording_slots.acquire(blocking=False):
                    raise AnalysisError("preview_busy")
                cleanup.callback(_r2_recording_slots.release)
            try:
                original = cleanup.enter_context(
                    open_private_file(record, item.case_id)
                )
                verify_open_file_contents(original, record.byte_size, checksum)
                original.seek(0)
                parsed = run_parser("audio_preview", original)
                # The child seeks on the shared descriptor. Reset the parent's buffer.
                original.seek(0, SEEK_END)
            except OSError:
                raise AnalysisError("source_unavailable") from None
            if parsed.get("status") != "complete":
                raise AnalysisError(parsed.get("reason", "unsupported_audio_format"))
        yield original, checksum, parsed


def playback_message(error):
    if error.code == "preview_busy":
        return PREVIEW_BUSY_MESSAGE
    if error.code in {"source_changed", "source_unavailable"}:
        return "The retained recording is unavailable or its checksum has changed."
    return "This recording cannot be played in the reader."
