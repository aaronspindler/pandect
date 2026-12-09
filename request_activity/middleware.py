"""One private audit event for an HTTP request admitted to Pandect's ASGI app."""

import asyncio
import logging
import re
from time import monotonic
from uuid import uuid4

from django.conf import settings

from . import bodies
from .capture import RequestCapture
from .redaction import CredentialPolicy
from .requester import (
    PUBLIC_PAGES,
    browser_details,
    browser_fingerprint,
    client_address,
    ip_address_text,
    route_label,
    singleton,
)

logger = logging.getLogger("pandect.runtime")
SCOPE_KEY = "pandect.audit"
STORED_METHOD = re.compile(r"[A-Z]{1,16}\Z")
# Gunicorn and other ASGI adapters may derive scope.scheme from these headers.
PROXY_SCHEME_HEADERS = {
    ":scheme",
    "forwarded",
    "x-forwarded-proto",
    "x-forwarded-protocol",
    "x-forwarded-ssl",
}


class AuditRequest:
    def __init__(self, capture, scope):
        self.capture = capture
        self.event_id = uuid4()
        self.started = monotonic()
        occurred_at = capture.now()
        policy = CredentialPolicy.from_environment(
            capture.key, capture.version, request_path=scope["path"]
        )
        pairs = [
            (name.decode("latin-1"), value.decode("latin-1"))
            for name, value in scope.get("headers", ())
        ]
        protected = {name.lower() for name, _ in pairs if policy.header_kind(name)}
        retained = policy.headers(pairs)
        signals = [
            (key, value) for key, value in retained if key.lower() not in protected
        ]
        peer_host, peer_port = scope.get("client") or (None, None)
        server_host, server_port = scope.get("server") or (None, None)
        if protected & {"host", ":authority"}:
            server_host = server_port = None
        peer = ip_address_text(peer_host)
        address, source = client_address(
            peer, singleton(signals, capture.ip_header, 45), capture.trusted_proxies
        )
        user_agent = singleton(signals, "user-agent", 512)
        language = singleton(signals, "accept-language", 128)
        raw_path = scope.get("raw_path")
        path = raw_path.decode("latin-1") if raw_path else scope["path"]
        query = scope.get("query_string", b"").decode("latin-1")
        endpoint, _, query = policy.target(
            f"{path}?{query}" if query else path
        ).partition("?")
        method = scope["method"]
        content_types = [v for k, v in signals if k.lower() == "content-type"]
        encodings = [v for k, v in signals if k.lower() == "content-encoding"]
        content_type = content_types[0] if len(content_types) == 1 else ""
        encoding = encodings[0] if len(encodings) == 1 else ""
        withhold_reason = ""
        if protected & {"content-type", "content-encoding"}:
            withhold_reason = "protected_body_framing"
        elif len(content_types) > 1 or len(encodings) > 1:
            withhold_reason = "ambiguous_body_framing"
        self.body = bodies.BodyCapture(
            self.event_id,
            content_type,
            policy,
            content_encoding=encoding,
            withhold_reason=withhold_reason,
        )
        self.body_complete = False
        self.body_failed = False
        self.finished = False
        self.observed_bytes = 0
        self.public_page = scope["path"] in PUBLIC_PAGES
        self.details = {
            "path": endpoint,
            "query": query,
            "headers": retained,
            "method": method,
            "http_version": scope.get("http_version"),
            "scheme": None if PROXY_SCHEME_HEADERS & protected else scope.get("scheme"),
            "peer_ip": str(peer) if peer else None,
            "peer_port": peer_port,
            "server_host": server_host,
            "server_port": server_port,
            "ip_source": source,
            "outcome": "pending",
            "authentication": "unknown",
            "content_type": singleton(signals, "content-type", 8192),
            "content_length": singleton(signals, "content-length", 20) or None,
            **browser_details(user_agent, signals),
        }
        self.event = {
            "event_id": str(self.event_id),
            "occurred_at": occurred_at.isoformat(),
            "method": method if STORED_METHOD.fullmatch(method) else "OTHER",
            "route": route_label(scope["path"]),
            "ip": address,
            "fingerprint": browser_fingerprint(
                user_agent, language, capture.key, capture.version
            ),
            "public_html": False,
            "status": None,
            "account_id": None,
            "details": self.details,
        }

    def observe_body(self, chunk, complete):
        self.observed_bytes += len(chunk)
        if self.body_failed:
            return
        try:
            if chunk:
                self.body.feed(chunk)
            self.body_complete = complete
        except Exception:
            self.body_failed = True

    def identify(self, user):
        # Long-lived streams revalidate sessions. Keep the actor of this request,
        # including on logout, when its session ends before the response does.
        if self.event["account_id"] is None:
            if user.is_authenticated:
                self.event["account_id"] = str(user.pk)
                self.details["authentication"] = "authenticated"
            else:
                self.details["authentication"] = "anonymous"

    def response_start(self, message):
        status = message["status"]
        self.event["status"] = status
        if self.public_page and self.event["method"] == "GET" and 200 <= status < 300:
            self.event["public_html"] = any(
                name.lower() == b"content-type"
                and value.lower().split(b";", 1)[0].strip() == b"text/html"
                for name, value in message.get("headers", ())
            )

    def finish(self, response_complete):
        if self.finished:
            return
        self.finished = True
        self.details["elapsed_ms"] = int((monotonic() - self.started) * 1000)
        self.details["outcome"] = "complete" if response_complete else "interrupted"

        def publish(body):
            if self.body_failed:
                body = {
                    "state": "unavailable",
                    "observed_bytes": self.observed_bytes,
                    "captured_bytes": 0,
                    "reason": "capture_failed",
                }
            self.details["body"] = body
            if body["state"] == "unavailable":
                self.capture.note_gap()
            try:
                return self.capture.enqueue(self.event) and not self.body_failed
            except Exception:
                self.capture.note_gap()
                return False

        try:
            self.body.finish(self.body_complete, publish)
        except Exception:
            self.capture.note_gap()


def identify_request(request, user):
    if audit := getattr(request, "scope", {}).get(SCOPE_KEY):
        audit.identify(user)


class RequestAuditMiddleware:
    def __init__(self, app):
        self.app = app
        self.capture = None
        self.started = False

    def start(self):
        self.started = True
        if settings.PANDECT_REQUEST_ACTIVITY_ENABLED:
            try:
                capture = RequestCapture.from_environment(logger)
                capture.start()
            except OSError, RuntimeError, ValueError:
                logger.warning(
                    "Request activity capture could not start. Check its settings."
                )
            else:
                self.capture = capture

    def stop(self):
        if self.capture is not None:
            bodies.drain_body_writers(timeout=3.0)
            self.capture.stop()
        self.capture = None
        self.started = False

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            if not self.started:
                self.start()
            try:
                return await self.app(scope, receive, send)
            finally:
                await asyncio.to_thread(self.stop)
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if not self.started:
            self.start()
        if self.capture is None:
            return await self.app(scope, receive, send)
        try:
            audit = AuditRequest(self.capture, scope)
        except Exception:
            # Telemetry is optional; even malformed input must reach normal
            # application validation. Never log an exception containing input.
            self.capture.note_gap()
            return await self.app(scope, receive, send)
        complete = False

        async def observe_send(message):
            nonlocal complete
            await send(message)
            if message["type"] == "http.response.start":
                audit.response_start(message)
            elif message["type"] == "http.response.body":
                complete = not message.get("more_body", False)

        try:
            try:
                await self.capture.begin(audit.event)
            except Exception:
                self.capture.note_gap()
            return await self.app({**scope, SCOPE_KEY: audit}, receive, observe_send)
        finally:
            # Dispatch normally finalized before its console writes. Covers an
            # early dispatcher failure, or an ASGI app without console logging.
            audit.finish(complete)
