"""Serve Django HTTP and case change streams from one Gunicorn ASGI worker."""

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial

import django
from django.core.handlers.asgi import get_script_prefix

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup(set_prefix=False)

from cases.events import application as case_events  # noqa: E402
from config.http_body import PandectASGIHandler  # noqa: E402
from config.request_logging import track_request  # noqa: E402
from request_activity.middleware import SCOPE_KEY, RequestAuditMiddleware  # noqa: E402

http_application = PandectASGIHandler()
logger = logging.getLogger("pandect.http")
# Keep console writes out of the executor used for request I/O.
http_log_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pandect-http")


async def write_http_log(function, *args, **kwargs):
    await asyncio.get_running_loop().run_in_executor(
        http_log_executor, copy_context().run, partial(function, *args, **kwargs)
    )


async def dispatch(scope, receive, send):
    if scope["type"] != "http":
        await case_events(scope, receive, send)
        return

    prefix = get_script_prefix(scope).rstrip("/")
    path = scope["path"]
    handler = (
        case_events
        if path.startswith(("/events/", f"{prefix}/events/"))
        else http_application
    )
    if prefix and path.startswith(f"{prefix}/"):
        path = path.removeprefix(prefix)

    audit = scope.get(SCOPE_KEY)
    with track_request(
        scope["method"], path, audit.event_id if audit else None
    ) as trace:
        status = None
        response_bytes = 0
        complete = False

        async def send_response(message):
            nonlocal status, response_bytes, complete
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                chunk_size = len(message.get("body", b""))
                first_bytes = chunk_size > 0 and response_bytes == 0
                response_bytes += chunk_size
                complete = not message.get("more_body", False)
                if first_bytes and trace.route == "case_events" and status == 200:
                    await write_http_log(
                        logger.info, "event=http_stream_opened route=case_events"
                    )

        application_error = None
        try:
            await handler(scope, receive, send_response)
        except Exception as error:
            application_error = error
            raise
        finally:
            if audit is not None:
                audit.details["route_name"] = trace.route
                audit.details["response_bytes"] = response_bytes
            elapsed_ms = trace.elapsed_ms()
            if application_error is not None:
                await write_http_log(
                    logger.error,
                    "event=http_application_error route=%s",
                    trace.route,
                    exc_info=application_error,
                )
            await write_http_log(
                trace.report,
                status,
                outcome="complete" if complete else "interrupted",
                elapsed_ms=elapsed_ms,
                response_bytes=response_bytes,
            )


application = RequestAuditMiddleware(dispatch)
