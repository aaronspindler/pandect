"""Keep private pages, request details, and exceptions out of shared outputs."""

import logging
import re
from urllib.parse import unquote

from django.utils.cache import add_never_cache_headers
from django.utils.crypto import salted_hmac
from gunicorn.glogging import Logger

from request_activity import capture_enabled
from request_activity.capture import RequestCapture

from .request_logging import active_request, resolved_route

TOKEN_PATH = re.compile(
    r"(/(?:invitations|accounts/(?:confirm-email|password/reset/key))/)[^/?\s\"'<>]+"
)
QUERY = re.compile(r"\?[^\s\"'<>]*")
PRIVATE_PATHS = ("/cases/", "/accounts/", "/invitations/", "/events/", "/admin/")


def redact_url(value):
    sanitized = TOKEN_PATH.sub(r"\1[redacted]", QUERY.sub("", str(value)))
    # A raw request target can encode route segments. Detect those credentials
    # without emitting the decoded target or introducing new log characters.
    if "%" in sanitized:
        decoded = unquote(sanitized)
        if TOKEN_PATH.sub(r"\1[redacted]", decoded) != decoded:
            return "[redacted]"
    return sanitized


def private_session(request):
    """Bind private pages to the authenticated account and this browser session."""
    user = getattr(request, "user", None)
    session = getattr(request, "session", None)
    if (
        request.path_info.startswith(PRIVATE_PATHS)
        and user is not None
        and user.is_authenticated
        and session is not None
        and session.session_key
    ):
        if not hasattr(request, "pandect_private_session"):
            marker = salted_hmac(
                "pandect.private-session",
                f"{user.pk}:{session.session_key}",
                algorithm="sha256",
            )
            if request.path_info.startswith("/admin/"):
                # Admin can show records and controls from more than one case.
                from cases.models import CaseMembership

                permissions = (
                    user.is_staff,
                    user.is_superuser,
                    sorted(user.get_all_permissions()),
                )
                marker.update(repr(permissions).encode())
                roles = (
                    CaseMembership.objects.filter(user=user)
                    .order_by("case_id")
                    .values_list("case_id", "role")
                )
                for case_id, role in roles.iterator():
                    marker.update(f"{case_id}:{role}\n".encode())
            request.pandect_private_session = marker.hexdigest()
        return request.pandect_private_session
    return ""


class PrivatePageMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        private_page = request.path_info.startswith(PRIVATE_PATHS)
        if private_page:
            add_never_cache_headers(response)
            # Preserve same-origin form Origin/Referer checks. `no-referrer`
            # makes browsers send Origin: null for ordinary form POSTs.
            response.setdefault("Referrer-Policy", "same-origin")
            response["X-Robots-Tag"] = "noindex"
            if session := private_session(request):
                response["X-Pandect-Session"] = session
        response.setdefault("X-Content-Type-Options", "nosniff")
        tile_source = ""
        if response.status_code == 200 and (
            origin := getattr(request, "map_tile_origin", "")
        ):
            tile_source = f" {origin}"
        response.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            f"img-src 'self' data:{tile_source}; font-src 'self'; object-src 'none'; "
            "base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
        )
        return response


class PrivateLogFilter(logging.Filter):
    def filter(self, record):
        trace = active_request.get()
        record.request_id = trace.id if trace else "-"
        status = getattr(record, "status_code", None)
        if record.name == "django.request" and not record.exc_info:
            # Pandect's HTTP summary already reports the status.
            return False
        if record.name == "django.request" or record.name.startswith(
            "django.security."
        ):
            route = resolved_route(getattr(record, "request", None))
            route = route or (trace.route if trace else "unresolved")
            event = (
                "http_exception" if record.name == "django.request" else "http_security"
            )
            record.msg = f"event={event} route={route} status={status or '-'}"
        elif record.name == "django.server":
            record.msg = f"event=development_server status={status or '-'}"
        elif record.name == "gunicorn.error" and (
            record.exc_info or str(record.msg).startswith("Invalid request from ip=")
        ):
            record.msg = "event=web_server_error"
        elif record.name == "django.db.backends.base" and record.exc_info:
            record.msg = "event=database_callback_error"
        else:
            record.msg = redact_url(record.getMessage())
        record.args = ()
        if record.exc_info and record.exc_info[0]:
            error_type, _, frame = record.exc_info
            name = error_type.__name__
            record.msg += (
                f" exception_type={name[:80] if name.isidentifier() else 'Exception'}"
            )
            if frame:
                while frame.tb_next:
                    frame = frame.tb_next
                module = frame.tb_frame.f_globals.get("__name__", "")
                if all(part.isidentifier() for part in module.split(".")):
                    record.msg += f" location={module[:160]}:{frame.tb_lineno}"
        record.exc_info = None
        record.exc_text = None
        return True


class PrivateAccessLogger(Logger):
    _redact_errors = PrivateLogFilter()

    def setup(self, cfg):
        super().setup(cfg)
        self.error_log.addFilter(self._redact_errors)
        self._capture_enabled = capture_enabled()
        self._request_capture = None

    def start_request_activity(self):
        if self._capture_enabled:
            try:
                capture = RequestCapture.from_environment(self)
                capture.start()
            except OSError, RuntimeError, ValueError:
                self.warning(
                    "Request activity capture could not start. Check its settings."
                )
            else:
                self._request_capture = capture

    def stop_request_activity(self):
        if self._request_capture is not None:
            self._request_capture.stop()

    @property
    def access_log_enabled(self):
        return self._request_capture is not None

    def access(self, resp, req, environ, request_time):
        # The ASGI entry point emits the operational request summary. This hook
        # only feeds the optional private request activity store.
        if self._request_capture is not None:
            self._request_capture.enqueue(resp, req, environ, request_time)
