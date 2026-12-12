"""Serve validated original recording bytes to authorized readers."""

import os
import re
from contextlib import ExitStack

from django.http import FileResponse, HttpResponse

from audio.previews import file_version, inspect_recording, playback_message
from core.analysis.errors import AnalysisError


class RecordingRange:
    """Give FileResponse exactly the requested bytes from the verified file."""

    def __init__(self, original, version, start, length, cleanup):
        self.original = original
        self.offset = start
        self.version = version
        self.remaining = length
        self.cleanup = cleanup

    def read(self, size):
        if not self.remaining:
            return b""
        chunk = os.pread(self.original.fileno(), min(size, self.remaining), self.offset)
        if self.version != file_version(self.original):
            raise OSError("The retained recording changed during playback.")
        self.offset += len(chunk)
        if not chunk:
            raise OSError("The retained recording ended during playback.")
        self.remaining -= len(chunk)
        return chunk

    def close(self):
        self.cleanup.close()


def playback_response(request, item, *, attachment=None):
    with ExitStack() as cleanup:
        response = _playback(request, item, attachment, cleanup)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _playback(request, item, attachment, cleanup):
    try:
        original, checksum, parsed, version = cleanup.enter_context(
            inspect_recording(item, actor_id=request.user.pk, attachment=attachment)
        )
    except AnalysisError as error:
        return HttpResponse(
            playback_message(error),
            status=503 if error.code == "preview_busy" else 422,
            content_type="text/plain",
        )
    total = item.byte_size if attachment is None else attachment.byte_size
    etag = f'"{checksum}"'
    start, end, status = 0, total - 1, 200
    requested = request.headers.get("Range", "")
    if requested and request.headers.get("If-Range", etag) == etag:
        match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", requested[:81])
        if not match or not any(match.groups()) or len(requested) > 80:
            status = 416
        else:
            first, last = match.groups()
            if first:
                start = int(first)
                end = min(int(last), end) if last else end
            else:
                start = max(0, total - int(last))
            status = 206 if 0 <= start <= end < total else 416
    length = end - start + 1 if status != 416 else 0
    extension = "m4a" if parsed["format"] == "M4A" else "wav"
    headers = {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Content-Disposition": f'inline; filename="recording.{extension}"',
        "Content-Length": length,
    }
    content_type = parsed["content_type"]
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    elif status == 416:
        headers["Content-Range"] = f"bytes */{total}"
    if not length or request.method == "HEAD":
        return HttpResponse(status=status, content_type=content_type, headers=headers)
    response = FileResponse(
        RecordingRange(original, version, start, length, cleanup.pop_all()),
        status=status,
        content_type=content_type,
        headers=headers,
    )
    response.block_size = 64 * 1024
    return response
