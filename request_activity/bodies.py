"""Bounded, private storage for the audit copy of an admitted HTTP body."""

import fcntl
import os
import re
import stat
import threading
from collections import deque
from contextlib import contextmanager, suppress
from itertools import batched
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.utils.http import parse_header_parameters

from .redaction import UnsafeBody

# Limits apply to the private audit writer, independently of request admission.
MAX_WRITERS = 12
MAX_QUEUE_BYTES = 4 * 1024 * 1024
MAX_QUEUE_CHUNKS = 128
STRUCTURED_LIMIT = 16 * 1024 * 1024
PART_HEADERS_LIMIT = 8192
PUBLISH_SECONDS = 2.0

_slots = threading.BoundedSemaphore(MAX_WRITERS)
_workers = set()
_workers_condition = threading.Condition()
_capture_dirs = {}
_directories_lock = threading.Lock()


def _directory():
    configured = os.environ.get("PANDECT_REQUEST_ACTIVITY_BODY_DIR")
    path = (
        Path(configured)
        if configured
        else settings.BASE_DIR / "data" / "request-bodies"
    )
    if not path.is_absolute():
        raise OSError("The private request body directory is not configured.")
    return path


def _open_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if info.st_mode & 0o077 or info.st_uid != os.geteuid():
        os.close(fd)
        raise PermissionError(
            "Request bodies require a private, service-owned directory."
        )
    return fd


def _create_default_directory(path):
    # A fresh native checkout may not have its data directory yet.
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.mkdir(mode=0o700, exist_ok=True)


def _writer_directory():
    # Keep a shared lock until process exit: a finished body's event may still
    # be in the producer's memory queue. Maintenance needs an exclusive lock.
    path = _directory()
    with _directories_lock:
        if path not in _capture_dirs:
            if not os.environ.get("PANDECT_REQUEST_ACTIVITY_BODY_DIR"):
                _create_default_directory(path)
            fd = _open_directory(path)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise
            _capture_dirs[path] = fd
        return _capture_dirs[path]


def _verify_body_volume(parent):
    # The producer pins its original directory for the offline cleanup lock.
    # Never publish against that inode after an operator swaps the mount.
    if not os.path.samestat(os.fstat(parent), _directory().stat(follow_symlinks=False)):
        raise OSError("Request body volume changed during capture.")


def _stem(event_id):
    return str(UUID(str(event_id)))


def open_body(event_id, *, expected_size=None):
    name = _stem(event_id) + ".body"
    parent = _open_directory(_directory())
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_mode & 0o077
        or info.st_uid != os.geteuid()
    ):
        os.close(fd)
        raise PermissionError("Request bodies require a private regular file.")
    if expected_size is not None and info.st_size != expected_size:
        os.close(fd)
        raise OSError("Retained body size differs from its request record.")
    return os.fdopen(fd, "rb")


def _unlink(fd, name):
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=fd)


@contextmanager
def _deletion_directory():
    directory = _directory()
    parent = _open_directory(directory)
    try:
        # A producer must leave the deletion pending if it is looking at a
        # replacement volume. The original file may still exist on the old one.
        with _directories_lock:
            pinned = _capture_dirs.get(directory)
        if pinned is not None and not os.path.samestat(
            os.fstat(pinned), os.fstat(parent)
        ):
            raise OSError("Request body volume changed before deletion.")
        yield parent
    finally:
        os.close(parent)


@contextmanager
def erasing_retained_body(event_id, *, capture_pending=False):
    """Keep volume-local proof of removal until the deletion ledger commits."""
    name = _stem(event_id)
    receipt = name + ".deleting"
    with _deletion_directory() as parent:
        try:
            marker = os.stat(receipt, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            try:
                saved = os.stat(name + ".body", dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                if not capture_pending:
                    raise
                # A crash may leave only staging bytes. Unlink staging first,
                # then the published name, so a racing link can never survive.
                saved = os.stat(name + ".part", dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(saved.st_mode):
                raise OSError("Retained body is not a regular file.") from None
            fd = os.open(
                receipt,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent,
            )
            os.close(fd)
        else:
            if not stat.S_ISREG(marker.st_mode) or marker.st_size:
                raise OSError("Invalid retained body deletion receipt.")
        # Persist proof before unlinking, including on a retry after a failed sync.
        os.fsync(parent)
        _unlink(parent, name + ".part")
        _unlink(parent, name + ".body")
        os.fsync(parent)
        _verify_body_volume(parent)
        yield
        _unlink(parent, receipt)
        os.fsync(parent)


@contextmanager
def offline_body_directory():
    """Exclude active producers and pin the directory being reconciled."""
    directory = _directory()
    if (
        not os.environ.get("PANDECT_REQUEST_ACTIVITY_BODY_DIR")
        and not directory.exists()
    ):
        from .store import require_bodyless_history

        # Metadata-only installations may never have opened a body writer.
        require_bodyless_history()
        _create_default_directory(directory)
    with _deletion_directory() as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd


def clean_orphan_files(fd, find_orphans, batch_size):
    def candidates(entries):
        for entry in entries:
            stem, _, suffix = entry.name.rpartition(".")
            if suffix in {"part", "body", "deleting"}:
                with suppress(ValueError):
                    event_id = UUID(stem)
                    if str(event_id) == stem:
                        yield event_id, suffix

    removed = 0
    with os.scandir(fd) as entries:
        for batch in batched(candidates(entries), batch_size, strict=False):
            files = find_orphans(batch)
            _verify_body_volume(fd)
            for event_id, suffix in files:
                _unlink(fd, f"{event_id}.{suffix}")
                removed += 1
    os.fsync(fd)
    _verify_body_volume(fd)
    return removed


def drain_body_writers(timeout=3.0):
    with _workers_condition:
        return _workers_condition.wait_for(lambda: not _workers, timeout)


class _Multipart:
    """Preserve ordinary MIME framing and stream file parts without buffering a file."""

    def __init__(self, boundary, policy, write):
        if not re.fullmatch(r"[ -~]{1,70}", boundary) or boundary.endswith(" "):
            raise UnsafeBody("invalid_multipart")
        self.marker = b"--" + boundary.encode("ascii")
        self.policy = policy
        self.write = write
        self.pending = bytearray()
        self.state = "first"
        self.field = ""
        self.field_data = None

    def _headers(self, block):
        output = []
        seen = set()
        disposition = None
        for line in block.split(b"\r\n"):
            head, sep, tail = line.partition(b":")
            if not sep or not re.fullmatch(rb"[A-Za-z0-9-]+", head):
                raise UnsafeBody("invalid_part_headers")
            key = head.decode("ascii").lower()
            if key in seen:
                raise UnsafeBody("ambiguous_part_headers")
            seen.add(key)
            value = tail.decode("utf-8").strip()
            if key == "content-disposition":
                if len(re.findall(r";\s*name(?:\*[^;=]*)?\s*=", value, re.I)) != 1:
                    raise UnsafeBody("ambiguous_disposition")
                kind, params = parse_header_parameters(value)
                if kind != "form-data" or not params.get("name"):
                    raise UnsafeBody("invalid_disposition")
                disposition = params
            if key == "content-type" and value.lower().startswith("multipart/"):
                raise UnsafeBody("nested_multipart")
            if key == "content-transfer-encoding" and value.lower() not in {
                "binary",
                "8bit",
                "7bit",
            }:
                raise UnsafeBody("encoded_part")
            updated = self.policy.header(key, value)
            output.append(
                line if updated == value else head + b": " + updated.encode("utf-8")
            )
        if disposition is None:
            raise UnsafeBody("missing_disposition")
        self.field = disposition["name"]
        # Never send a credential-valued field to staging, even if labelled as a file.
        self.field_data = (
            None
            if disposition.get("filename") and not self.policy.field_kind(self.field)
            else bytearray()
        )
        self.write(b"\r\n".join(output) + b"\r\n\r\n")

    def _value(self, data):
        if self.field_data is None:
            self.write(data)
        else:
            if len(self.field_data) + len(data) > STRUCTURED_LIMIT:
                raise UnsafeBody("field_too_large")
            self.field_data.extend(data)

    def _finish_field(self):
        if self.field_data is not None:
            data = bytes(self.field_data)
            if self.policy.field_kind(self.field):
                data = self.policy.safe_field(self.field, data).encode("ascii")
            else:
                value = data.decode("utf-8", "surrogateescape")
                protected = self.policy.url_value(value, self.field)
                if protected != value:
                    data = protected.encode("utf-8", "surrogateescape")
            self.write(data)
        self.field_data = None

    def feed(self, chunk):
        self.pending.extend(chunk)
        while True:
            if self.state == "first":
                if len(self.pending) < len(self.marker):
                    return
                if not self.pending.startswith(self.marker):
                    raise UnsafeBody("invalid_multipart")
                del self.pending[: len(self.marker)]
                self.write(self.marker)
                self.state = "delimiter"
            elif self.state == "delimiter":
                if len(self.pending) < 2:
                    return
                suffix = bytes(self.pending[:2])
                if suffix == b"--":
                    self.state = "end"
                elif suffix == b"\r\n":
                    self.state = "headers"
                else:
                    raise UnsafeBody("invalid_boundary")
                self.write(suffix)
                del self.pending[:2]
            elif self.state == "headers":
                end = self.pending.find(b"\r\n\r\n")
                if end < 0 and len(self.pending) <= PART_HEADERS_LIMIT:
                    return
                if (
                    not 0 <= end <= PART_HEADERS_LIMIT
                    or self.marker in self.pending[:end]
                ):
                    raise UnsafeBody("invalid_part_headers")
                self._headers(bytes(self.pending[:end]))
                del self.pending[: end + 4]
                self.state = "value"
            elif self.state == "value":
                index = self.pending.find(self.marker)
                if index < 0:
                    # Django's parser detects the marker anywhere. Keep CRLF as
                    # well so malformed/disagreeing delimiters fail closed.
                    count = len(self.pending) - len(self.marker) - 2
                    if count > 0:
                        self._value(self.pending[:count])
                        del self.pending[:count]
                    return
                if index < 2 or self.pending[index - 2 : index] != b"\r\n":
                    raise UnsafeBody("invalid_boundary")
                self._value(self.pending[: index - 2])
                self._finish_field()
                self.write(b"\r\n" + self.marker)
                del self.pending[: index + len(self.marker)]
                self.state = "delimiter"
            else:
                if self.pending not in (b"", b"\r", b"\r\n"):
                    raise UnsafeBody("invalid_multipart_epilogue")
                return

    def finish(self, complete):
        if not complete or self.state != "end" or self.pending not in (b"", b"\r\n"):
            raise UnsafeBody("incomplete_multipart")
        self.write(self.pending)


class _BodyOutput:
    def __init__(self, capture, write):
        # Proxies may combine duplicate fields. A comma outside a quoted
        # parameter makes Content-Type ambiguous even when it follows a parameter.
        declaration = capture.content_type
        if "," in declaration and "," in re.sub(r'"(?:\\.|[^"\\])*"', "", declaration):
            raise UnsafeBody("ambiguous_content_type")
        content_type, params = parse_header_parameters(declaration)
        if content_type and not re.fullmatch(
            r"[a-z0-9!#$&^_.+*-]+/[a-z0-9!#$&^_.+*-]+", content_type
        ):
            raise UnsafeBody("invalid_content_type")
        encoding = capture.content_encoding.strip().lower()
        if encoding not in {"", "identity"}:
            raise UnsafeBody("encoded_body")
        self.form = None
        self.multipart = None
        self.write = write
        self.data = bytearray()
        if content_type in {"application/x-www-form-urlencoded", "multipart/form-data"}:
            if params.get("charset", "utf-8").lower() not in {"utf-8", "utf8"}:
                raise UnsafeBody("unsupported_form_charset")
        if content_type == "application/x-www-form-urlencoded":
            self.form = capture.policy.form
        elif content_type == "application/json" or content_type.endswith("+json"):
            self.form = capture.policy.json
        elif content_type == "multipart/form-data":
            if (
                len(
                    re.findall(
                        r";\s*boundary(?:\*[^;=]*)?\s*=", capture.content_type, re.I
                    )
                )
                != 1
            ):
                raise UnsafeBody("ambiguous_boundary")
            self.multipart = _Multipart(
                params.get("boundary", ""), capture.policy, write
            )
        elif content_type.startswith("multipart/"):
            raise UnsafeBody("unsupported_multipart")

    def feed(self, data):
        if self.form is not None:
            if len(self.data) + len(data) > STRUCTURED_LIMIT:
                raise UnsafeBody("structured_body_too_large")
            self.data.extend(data)
        elif self.multipart is not None:
            self.multipart.feed(data)
        else:
            self.write(data)

    def finish(self, complete):
        if self.form is not None:
            if not complete:
                raise UnsafeBody("incomplete_structured_body")
            self.write(self.form(bytes(self.data)))
        elif self.multipart is not None:
            self.multipart.finish(complete)


class BodyCapture:
    """A nonblocking tap on admitted chunks; completion delivers metadata once."""

    def __init__(
        self, event_id, content_type, policy, *, content_encoding="", withhold_reason=""
    ):
        self.name = _stem(event_id)
        self.content_type = content_type
        self.content_encoding = content_encoding
        self.withhold_reason = withhold_reason
        self.policy = policy
        self.condition = threading.Condition()
        self.chunks = deque()
        self.queued_bytes = 0
        self.observed_bytes = 0
        self.started = False
        self.finished = False
        self.complete = False
        self.failure = None
        self.callback = None
        self.delivered = False

    def feed(self, chunk):
        if not chunk:
            return
        with self.condition:
            self.observed_bytes += len(chunk)
            if self.failure or self.finished:
                return
            if self.withhold_reason:
                self.failure = ("withheld", self.withhold_reason)
                return
            if (
                self.queued_bytes + len(chunk) > MAX_QUEUE_BYTES
                or len(self.chunks) >= MAX_QUEUE_CHUNKS
            ):
                self.failure = ("unavailable", "writer_backpressure")
                self.chunks.clear()
            elif not self.started and not self._start():
                self.failure = ("unavailable", "writers_busy")
            else:
                self.chunks.append(chunk)
                self.queued_bytes += len(chunk)
            self.condition.notify()

    def _start(self):
        if not _slots.acquire(blocking=False):
            return False
        worker = threading.Thread(
            target=self._run, name="request-audit-body", daemon=True
        )
        with _workers_condition:
            _workers.add(worker)
        try:
            worker.start()
        except RuntimeError:
            with _workers_condition:
                _workers.remove(worker)
                _workers_condition.notify_all()
            _slots.release()
            return False
        self.started = True
        return True

    def finish(self, complete, callback):
        with self.condition:
            if self.finished:
                return
            self.finished = True
            self.complete = complete
            self.callback = callback
            self.condition.notify()
            if self.failure:
                state, reason = self.failure
            elif not self.started:
                state, reason = ("empty" if complete else "unread"), ""
            else:
                # A hung filesystem must not suppress the request record. This
                # timer only exists for one of the bounded active writer slots.
                self.timer = threading.Timer(PUBLISH_SECONDS, self._expired)
                self.timer.daemon = True
                try:
                    self.timer.start()
                    return
                except RuntimeError:
                    self.failure = ("unavailable", "writers_busy")
                    state, reason = self.failure
        self._deliver(state, 0, reason)

    def _expired(self):
        with self.condition:
            if self.delivered:
                return
            self.failure = ("unavailable", "storage_timeout")
            self.chunks.clear()
            self.condition.notify_all()
        self._deliver("unavailable", 0, "storage_timeout")

    def _deliver(self, state, captured_bytes, reason):
        with self.condition:
            if self.delivered or self.callback is None:
                return False
            if self.failure:
                state, reason = self.failure
                captured_bytes = 0
            self.delivered = True
            callback = self.callback
            timer = getattr(self, "timer", None)
            if timer:
                timer.cancel()
        accepted = callback(
            {
                "state": state,
                "observed_bytes": self.observed_bytes,
                "captured_bytes": captured_bytes,
                "reason": reason,
            }
        )
        return accepted is not False and state in {"partial", "complete"}

    def _next(self):
        with self.condition:
            self.condition.wait_for(
                lambda: self.failure or self.finished or self.chunks
            )
            if self.failure:
                raise OSError("Body capture stopped")
            if self.chunks:
                chunk = self.chunks.popleft()
                self.queued_bytes -= len(chunk)
                return chunk
            return None

    def _run(self):
        parent = None
        part = self.name + ".part"
        final = self.name + ".body"
        created = published = keep = False
        try:
            parent = _writer_directory()
            _verify_body_volume(parent)
            fd = os.open(
                part,
                os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=parent,
            )
            created = True
            with os.fdopen(fd, "wb") as stream:
                output = _BodyOutput(self, stream.write)
                while (chunk := self._next()) is not None:
                    output.feed(chunk)
                output.finish(self.complete)
                size = stream.tell()
                stream.flush()
                os.fsync(stream.fileno())
            os.link(
                part, final, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False
            )
            published = True
            os.unlink(part, dir_fd=parent)
            os.fsync(parent)
            _verify_body_volume(parent)
            keep = self._deliver("complete" if self.complete else "partial", size, "")
        except (OSError, ValueError, RecursionError) as error:
            if isinstance(error, UnsafeBody):
                failure = ("withheld", str(error))
            elif isinstance(error, (ValueError, RecursionError)):
                failure = ("withheld", "invalid_content")
            else:
                failure = ("unavailable", "storage_unavailable")
            with self.condition:
                self.failure = self.failure or failure
                self.chunks.clear()
                state, reason = self.failure
            self._deliver(state, 0, reason)
        finally:
            try:
                if parent is not None and created:
                    with suppress(OSError):
                        _unlink(parent, part)
                        if published and not keep:
                            _unlink(parent, final)
            finally:
                self.chunks.clear()
                _slots.release()
                with _workers_condition:
                    _workers.remove(threading.current_thread())
                    _workers_condition.notify_all()
