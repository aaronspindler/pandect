"""Bound ASGI request bodies after the route and upload permissions are known."""

import asyncio
import tempfile

from django.conf import settings
from django.core.handlers.asgi import ASGIHandler

from .request_capacity import RequestCapacity

PUBLIC_BODY_SLOTS = RequestCapacity(8, source=2)
PRIVATE_BODY_SLOTS = RequestCapacity(16, source=4, user=3)


class RequestBody:
    def __init__(self, receive, audit=None):
        self.receive = receive
        self.audit = audit
        self.watch_disconnect = asyncio.Event()
        # Only authorized uploads roll over to disk before multipart parsing.
        self.file = tempfile.SpooledTemporaryFile(mode="w+b")
        self.slot = None

    def admit(self, *, private, source, user=None):
        slots = PRIVATE_BODY_SLOTS if private else PUBLIC_BODY_SLOTS
        subjects = {"source": source}
        if private and user is not None:
            subjects["user"] = user
        if status := slots.acquire(**subjects):
            return status
        self.slot = slots, subjects
        return None

    def release(self):
        if self.slot is not None:
            slots, subjects = self.slot
            slots.release(**subjects)
            self.slot = None

    async def __call__(self):
        # Django's concurrent disconnect watcher must not take the next body chunk.
        await self.watch_disconnect.wait()
        while True:
            message = await self.receive()
            if message["type"] == "http.disconnect":
                return message

    def write_to_disk(self, chunk):
        self.file.rollover()
        self.file.write(chunk)

    async def load(self, limit, *, allow_files, idle_seconds):
        total = 0
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(idle_seconds) as idle:
            while True:
                message = await self.receive()
                if message["type"] == "http.disconnect":
                    raise ConnectionAbortedError
                chunk = message.get("body", b"")
                total += len(chunk)
                if total > limit:
                    return None
                if chunk:
                    idle.reschedule(loop.time() + idle_seconds)
                    if allow_files and total > settings.FILE_UPLOAD_MAX_MEMORY_SIZE:
                        await asyncio.to_thread(self.write_to_disk, chunk)
                    else:
                        self.file.write(chunk)
                complete = not message.get("more_body", False)
                if self.audit is not None:
                    self.audit.observe_body(chunk, complete)
                if complete:
                    self.watch_disconnect.set()
                    return total


class PandectASGIHandler(ASGIHandler):
    async def handle(self, scope, receive, send):
        body = RequestBody(receive, scope.get("pandect.audit"))
        try:
            await super().handle({**scope, "pandect.body": body}, body, send)
        finally:
            body.release()

    async def read_body(self, receive):
        # ProductUploadAccessMiddleware fills this file after authentication and
        # URL resolution. An early middleware response or 404 needs no body.
        return receive.file

    async def run_get_response(self, request):
        response = await super().run_get_response(request)
        if response.streaming:
            # WhiteNoise and other early responses skip view middleware. Once
            # a stream is ready, discard any unused input and watch for closure.
            request.scope["pandect.body"].watch_disconnect.set()
        return response
