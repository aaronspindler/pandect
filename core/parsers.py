"""Bounded parser transport; domain decoding runs in an isolated child.

The release image requires an operating-system sandbox before decoding.
Child input contains original bytes and options only.
"""

import fcntl
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from importlib import import_module
from pathlib import Path
from threading import BoundedSemaphore, Condition

# Isolated script execution omits the project root. Add only the root derived
# from this trusted runner, never a caller-supplied path or working directory.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.parser_contract import (
    MAX_BYTES,
    MAX_OUTPUT,
    MAX_TRANSCRIPTION_PCM_BYTES,
    MAX_TRANSCRIPTION_SOURCE_BYTES,
    ParserFailure,
)

PARSER_SECONDS = 20
TIMELINE_PARSER_SECONDS = 300
TIMELINE_PARSER_CPU_SECONDS = 240
SEEKABLE_OPERATIONS = {"audio_preview", "audio_timeline"}
PREVIEW_CONCURRENCY = 2
PREVIEW_WAIT_SECONDS = 5
PREVIEW_SCOPE_WAITERS = 4
PREVIEW_WAITERS = BoundedSemaphore(16)
PREVIEW_BUSY_MESSAGE = "Preview is busy. Try again shortly."
_preview_condition = Condition()
_preview_actors = set()
_preview_cases = set()
_preview_queued = Counter()
PARSER_MODULES = {
    "bagit_receipt": "document.bagit_parser",
    "event_notices": "socialmedia.event_parser",
    "travel_history": "document.travel_parser",
    "document": "document.parsers",
    "droid_report": "document.droid_parser",
    "document_preview": "document.parsers",
    "assemblyline": "document.assemblyline",
    "email_attachments": "document.attachment_parser",
    "email_references": "document.parsers",
    "exhibit_inventory": "document.parsers",
    "image": "image.parsers",
    "ocr": "image.parsers",
    "plate_ocr": "image.analysis.plate_parser",
    "qr_codes": "image.analysis.qr_parser",
    "chat_bubbles": "image.analysis.chat_parser",
    "image_preview": "image.parsers",
    "image_similarity": "image.analysis.similarity_parser",
    "audio": "audio.parsers",
    "audio_preview": "audio.parsers",
    "audio_timeline": "audio.parsers",
    "audio_transcription": "audio.parsers",
    "geographic_context": "geo.parsers",
}


@contextmanager
def preview_slot(actor_id, case_id):
    """Bound interactive read and decode work across all preview types."""
    from core.analysis.errors import AnalysisError

    if not PREVIEW_WAITERS.acquire(blocking=False):
        raise AnalysisError("preview_busy")
    try:
        actor_key = ("actor", actor_id)
        case_key = ("case", case_id)
        with _preview_condition:
            if (
                max(_preview_queued[actor_key], _preview_queued[case_key])
                >= PREVIEW_SCOPE_WAITERS
            ):
                raise AnalysisError("preview_busy")
            _preview_queued.update((actor_key, case_key))
            try:
                admitted = _preview_condition.wait_for(
                    lambda: (
                        len(_preview_actors) < PREVIEW_CONCURRENCY
                        and actor_id not in _preview_actors
                        and case_id not in _preview_cases
                    ),
                    timeout=PREVIEW_WAIT_SECONDS,
                )
                if not admitted:
                    raise AnalysisError("preview_busy")
                _preview_actors.add(actor_id)
                _preview_cases.add(case_id)
            finally:
                for key in (actor_key, case_key):
                    _preview_queued[key] -= 1
                    if not _preview_queued[key]:
                        del _preview_queued[key]
    finally:
        PREVIEW_WAITERS.release()
    try:
        yield
    finally:
        with _preview_condition:
            _preview_actors.remove(actor_id)
            _preview_cases.remove(case_id)
            _preview_condition.notify_all()


@contextmanager
def original_preview(item, actor_id, kind):
    """Recheck the same acquisition and actor across slow reads and decoding."""
    from django.http import Http404

    from cases.permissions import get_case_for_verified_user
    from core.evidence.queries import scoped_evidence

    def check_access():
        case = get_case_for_verified_user(actor_id, item.case_id)
        if (
            not scoped_evidence(case, kind)
            .filter(
                pk=item.pk,
                file=item.file.name,
                byte_size=item.byte_size,
                sha256=item.sha256,
            )
            .exists()
        ):
            raise Http404

    try:
        with preview_slot(actor_id, item.case_id):
            check_access()
            yield
    finally:
        check_access()


def _input_byte_limit(operation):
    if operation == "audio_transcription":
        return MAX_TRANSCRIPTION_SOURCE_BYTES
    return MAX_BYTES


def read_source(source, *, maximum=None, operation=None, deadline=None):
    """Read retained bytes through case-scoped storage and verify their digest."""
    from django.conf import settings

    from core.analysis.errors import AnalysisError
    from core.storage import open_private_file

    record = source.attachment if source.attachment is not None else source.item
    original = getattr(record, "file", None)
    if not original:
        raise AnalysisError("retained_file_required")
    byte_limit = _input_byte_limit(operation)
    if maximum is None:
        maximum = (
            byte_limit
            if operation == "audio_transcription"
            else settings.PANDECT_ANALYSIS_MAX_BYTES
        )
    maximum = min(byte_limit, maximum)
    if getattr(record, "byte_size", maximum + 1) > maximum:
        raise AnalysisError("input_limit")
    expected = record.audio_sha256 if source.attachment is not None else record.sha256
    try:
        with open_private_file(
            record, source.item.case_id, deadline=deadline
        ) as stream:
            content = stream.read(maximum + 1)
    except OSError:
        raise AnalysisError("source_unavailable") from None
    if len(content) > maximum:
        raise AnalysisError("input_limit")
    if (
        len(content) != record.byte_size
        or hashlib.sha256(content).hexdigest() != expected
    ):
        raise AnalysisError("source_changed")
    return content, expected


def run_parser(operation, content, *, options=None):
    """Run isolated parsing with bounded bytes or a seekable audio original."""
    from core.analysis.errors import AnalysisError

    if operation not in PARSER_MODULES:
        raise AnalysisError("unsupported_parser")
    if isinstance(content, bytes):
        if len(content) > _input_byte_limit(operation):
            raise AnalysisError("input_limit")
    elif operation not in SEEKABLE_OPERATIONS:
        raise AnalysisError("input_limit")
    # The child's file-size limit applies to a regular file, while a pipe
    # would let communicate() buffer stdout before checking its length.
    with ExitStack() as cleanup:
        try:
            output = cleanup.enter_context(tempfile.TemporaryFile())
            scratch = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="pandect-parser-")
            )
        except OSError:
            raise AnalysisError("parser_unavailable") from None
        _run_child(operation, content, options, output, scratch)
        output.seek(0)
        if operation == "audio_transcription":
            # One metadata line followed by raw PCM avoids base64 overhead for
            # the full recording. Keep the metadata and PCM limits independent.
            stdout = output.readline(MAX_OUTPUT + 1).removesuffix(b"\n")
            pcm = output.read(MAX_TRANSCRIPTION_PCM_BYTES + 1)
            if len(pcm) > MAX_TRANSCRIPTION_PCM_BYTES:
                raise AnalysisError("parser_resource_limit")
        else:
            stdout = output.read(MAX_OUTPUT + 1)
    if len(stdout) > MAX_OUTPUT:
        raise AnalysisError("parser_resource_limit")
    try:
        value = json.loads(stdout)
    except ValueError, UnicodeError:
        raise AnalysisError("parser_failed") from None
    if not isinstance(value, dict):
        raise AnalysisError("parser_failed")
    if "error" in value:
        raise AnalysisError(value["error"])
    return (value, pcm) if operation == "audio_transcription" else value


def _run_child(operation, content, options, output, scratch):
    from core.analysis.errors import AnalysisError

    piped = isinstance(content, bytes)
    try:
        child_input = subprocess.PIPE if piped else content.fileno()
        if not piped and fcntl.fcntl(child_input, fcntl.F_GETFL) & os.O_ACCMODE:
            raise AnalysisError("parser_unavailable")
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                operation,
                json.dumps(options or {}),
            ],
            start_new_session=True,
            stdin=child_input,
            stdout=output,
            stderr=subprocess.DEVNULL,
            cwd=scratch,
            env={
                **{
                    key: value
                    for key, value in os.environ.items()
                    if key in {"PATH", "SYSTEMROOT", "PANDECT_REQUIRE_PARSER_SANDBOX"}
                },
                "TMPDIR": scratch,
                # Native geometry dependencies must not create an unbounded
                # numerical-library thread pool inside the bounded child.
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
            },
        )
    except OSError:
        raise AnalysisError("parser_unavailable") from None
    deadline = time.monotonic() + (
        TIMELINE_PARSER_SECONDS if operation == "audio_timeline" else PARSER_SECONDS
    )
    try:
        pending = content if piped else None
        while True:
            try:
                process.communicate(input=pending, timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                pending = None
                if time.monotonic() > deadline:
                    raise AnalysisError("parser_timeout") from None
                if sys.platform == "darwin":
                    usage = subprocess.run(
                        ["/bin/ps", "-axo", "pgid=,rss="],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        timeout=1,
                        check=False,
                    )
                    if (
                        usage.returncode == 0
                        and sum(
                            int(row.split()[1])
                            for row in usage.stdout.splitlines()
                            if row.split()[0] == str(process.pid).encode()
                        )
                        > 1024**2
                    ):
                        raise AnalysisError("parser_resource_limit") from None
    finally:
        # Reap native OCR children too, including after a parser crash.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
    if process.returncode != 0:
        raise AnalysisError("parser_resource_limit")


def _child():
    import resource

    operation = sys.argv[1]
    has_pcm = operation == "audio_transcription"
    file_limit = MAX_OUTPUT + 1 + MAX_TRANSCRIPTION_PCM_BYTES if has_pcm else MAX_OUTPUT
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    cpu_seconds = TIMELINE_PARSER_CPU_SECONDS if operation == "audio_timeline" else 15
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    logging.disable(logging.CRITICAL)
    pcm = b""
    try:
        module_name = PARSER_MODULES.get(operation)
        if module_name is None:
            raise ParserFailure("unsupported_parser")
        if os.environ.get("PANDECT_REQUIRE_PARSER_SANDBOX") == "true":
            from core.parser_sandbox import restrict_parser

            try:
                restrict_parser(
                    Path(__file__).resolve().parent.parent,
                    module_name.split(".")[0],
                    Path.cwd(),
                )
            except OSError:
                raise ParserFailure("parser_unavailable") from None
        if operation in SEEKABLE_OPERATIONS and sys.stdin.buffer.seekable():
            content = sys.stdin.buffer
        else:
            byte_limit = _input_byte_limit(operation)
            content = sys.stdin.buffer.read(byte_limit + 1)
            if len(content) > byte_limit:
                raise ParserFailure("input_limit")
        parser = import_module(module_name)
        value = parser.parse(operation, content, json.loads(sys.argv[2]))
        if has_pcm:
            value, pcm = value
        result = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        if len(result) > MAX_OUTPUT or len(pcm) > MAX_TRANSCRIPTION_PCM_BYTES:
            raise ParserFailure("parser_output_limit")
    except ParserFailure as error:
        result = json.dumps({"error": str(error)}).encode()
        pcm = b""
    except MemoryError:
        result = b'{"error":"parser_resource_limit"}'
        pcm = b""
    except Exception:
        result = b'{"error":"malformed_input"}'
        pcm = b""
    sys.stdout.buffer.write(result)
    if has_pcm:
        sys.stdout.buffer.write(b"\n")
        sys.stdout.buffer.write(pcm)


if __name__ == "__main__":
    _child()
