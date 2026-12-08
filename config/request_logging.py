"""Operational request metadata for ASGI, WSGI, and their application logs."""

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from http import HTTPMethod
from time import monotonic
from uuid import uuid4

from asgiref.sync import iscoroutinefunction
from django.utils.decorators import sync_and_async_middleware

logger = logging.getLogger("pandect.http")
ROUTE_NAME = re.compile(r"[a-zA-Z0-9_:-]{1,120}")
active_request = ContextVar("pandect_request", default=None)


def route_label(path):
    if path in ("/health/", "/events/health/"):
        return "event_health" if path.startswith("/events/") else "health"
    if path.startswith("/events/cases/"):
        return "case_events"
    if path.startswith("/static/"):
        return "static"
    return "unresolved"


def resolved_route(request):
    match = getattr(request, "resolver_match", None)
    name = match.view_name if match else ""
    return name if ROUTE_NAME.fullmatch(name) else None


class RequestLog:
    def __init__(self, method, path, request_id=None):
        self.id = request_id or uuid4()
        self.method = method if method in HTTPMethod.__members__ else "OTHER"
        self.route = route_label(path)
        self.started_at = monotonic()

    def elapsed_ms(self):
        return int((monotonic() - self.started_at) * 1000)

    def report(self, status, *, outcome, elapsed_ms, response_bytes=None):
        level = logging.INFO
        if status is not None and status >= 500:
            level = logging.ERROR
        elif status is None or status >= 400 or outcome == "interrupted":
            level = logging.WARNING
        logger.log(
            level,
            "event=http_request method=%s route=%s status=%s outcome=%s "
            "elapsed_ms=%s response_bytes=%s",
            self.method,
            self.route,
            status if status is not None else "-",
            outcome,
            elapsed_ms,
            response_bytes if response_bytes is not None else "-",
        )


@contextmanager
def track_request(method, path, request_id=None):
    request = RequestLog(method, path, request_id)
    token = active_request.set(request)
    try:
        yield request
    finally:
        active_request.reset(token)


@sync_and_async_middleware
def request_logging(get_response):
    if iscoroutinefunction(get_response):

        async def middleware(request):
            response = await get_response(request)
            if trace := active_request.get():
                trace.route = resolved_route(request) or trace.route
            return response

    else:

        def middleware(request):
            if trace := active_request.get():
                response = get_response(request)
                trace.route = resolved_route(request) or trace.route
                return response
            with track_request(request.method, request.path_info) as trace:
                response = get_response(request)
                trace.route = resolved_route(request) or trace.route
                trace.report(
                    response.status_code,
                    outcome="prepared",
                    elapsed_ms=trace.elapsed_ms(),
                    response_bytes=None
                    if response.streaming
                    else len(response.content),
                )
                return response

    return middleware
