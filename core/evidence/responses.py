"""HTTP responses shared by case evidence and call attachment routes."""

import logging
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from threading import Lock

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.core.handlers.asgi import ASGIRequest
from django.db import DatabaseError, transaction
from django.http import FileResponse, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.utils.text import get_valid_filename

from cases.permissions import case_context
from config.access import wants_json
from core.storage import private_file
from core.usage_budget import reserve

SAVE_UNCONFIRMED = (
    "The save could not be confirmed. Keep your original and retry this submission."
)
REMOTE_READ_SLOTS = 4
_remote_readers = set()
_remote_read_lock = Lock()
logger = logging.getLogger("pandect.storage")


class DownloadBusy(Exception):
    pass


@contextmanager
def _remote_slot(actor, size):
    maximum = settings.PANDECT_MAX_FILE_BYTES
    if not 0 < size <= maximum:
        raise OSError("Private media exceeds the download size limit.")
    with _remote_read_lock:
        if actor in _remote_readers or len(_remote_readers) >= REMOTE_READ_SLOTS:
            raise DownloadBusy
        _remote_readers.add(actor)
    try:
        with transaction.atomic():
            for scope, subject, capacity in (
                ("r2_download_actor", actor, 2 * maximum),
                ("r2_download_installation", "all", 16 * maximum),
            ):
                if not reserve(
                    scope,
                    subject,
                    amount=size,
                    limit=capacity,
                    window=timedelta(minutes=1),
                ):
                    raise DownloadBusy
        yield
    finally:
        with _remote_read_lock:
            _remote_readers.remove(actor)


class _RemoteFileResponse(StreamingHttpResponse):
    def __init__(self, request, original, size, filename):
        with ExitStack() as cleanup:
            cleanup.enter_context(_remote_slot(request.user.pk, size))
            download = original.storage.open_download(original.name, size, cleanup)
            if isinstance(request, ASGIRequest):
                # Django otherwise materializes a sync iterator for its ASGI handler.
                read = sync_to_async(download.read_chunk, thread_sensitive=False)

                async def contents():
                    try:
                        while chunk := await read():
                            yield chunk
                    finally:
                        await sync_to_async(
                            self.download_cleanup.close, thread_sensitive=False
                        )()

                body = contents()
            else:

                def contents():
                    try:
                        yield from iter(download.read_chunk, b"")
                    finally:
                        self.download_cleanup.close()

                body = contents()
            super().__init__(body, headers=_download_headers(filename, size))
            self.download_cleanup = cleanup.pop_all()

    def close(self):
        try:
            self.download_cleanup.close()
        finally:
            super().close()


def _download_headers(filename, size):
    return {
        "Content-Disposition": content_disposition_header(True, filename),
        "Content-Length": str(size),
        "Content-Type": "application/octet-stream",
    }


def error_response(request, code, message, status=400, errors=None):
    if wants_json(request):
        return JsonResponse(
            {"code": code, "message": message, "errors": errors or {}},
            status=status,
        )
    return render(
        request,
        "core/evidence/error.html",
        {"error_message": message},
        status=status,
    )


def detail_url(case, kind, item):
    return reverse(
        "core:evidence:detail",
        kwargs={"case_id": case.pk, "kind": kind, "evidence_id": item.pk},
    )


def file_download(request, case, kind, item, *, attachment=None):
    from core.r2_storage import PrivateR2Storage

    source = attachment if attachment is not None else item
    try:
        filename = get_valid_filename(source.original_filename)
    except SuspiciousFileOperation:
        prefix = "audio" if attachment is not None else "evidence"
        filename = f"{prefix}-{source.pk}"
    try:
        retained = private_file(source, case.pk)
        if isinstance(retained.storage, PrivateR2Storage):
            if request.method == "HEAD":
                return HttpResponse(
                    headers=_download_headers(filename, source.byte_size)
                )
            return _RemoteFileResponse(request, retained, source.byte_size, filename)
        original = retained.open("rb")
    except DownloadBusy:
        logger.info(
            "event=download_busy target=%s/%s case_id=%s",
            source._meta.object_name,
            source.pk,
            case.pk,
        )
        if wants_json(request):
            response = error_response(
                request,
                "download_busy",
                "Downloads are busy. Try again in a minute.",
                429,
            )
        else:
            response = render(
                request,
                "core/evidence/unavailable.html",
                case_context(case, request.user)
                | {"item": item, "kind": kind, "busy": True},
                status=429,
            )
        response["Retry-After"] = "60"
        return response
    except OSError, ValueError, DatabaseError:
        logger.warning(
            "event=download_unavailable target=%s/%s case_id=%s",
            source._meta.object_name,
            source.pk,
            case.pk,
        )
        return render(
            request,
            "core/evidence/unavailable.html",
            case_context(case, request.user) | {"item": item, "kind": kind},
            status=503,
        )
    return FileResponse(
        original,
        as_attachment=True,
        filename=filename,
        content_type="application/octet-stream",
    )
