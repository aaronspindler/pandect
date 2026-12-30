"""Authentication gate for investigator views, including enhanced uploads."""

from asyncio import wait_for
from functools import wraps
from ipaddress import IPv6Address, IPv6Network, ip_address

from allauth.account.adapter import get_adapter
from allauth.core.ratelimit import consume_or_429
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.deprecation import MiddlewareMixin

from accounts.adapter import INVITATION_COOKIE, INVITATION_COOKIE_AGE
from accounts.verification import has_verified_email
from cases.permissions import get_case
from core.evidence.uploads import (
    CASE_FILE_FORMS,
    INSTAGRAM_UPLOAD_ROUTES,
    TRANSFER_MULTIPART_OVERHEAD,
    TRANSFER_UPLOAD_CHUNK,
    TRANSFER_UPLOAD_ROUTES,
    admin_accepts_file,
    instagram_upload_open,
    request_file_limit,
    transfer_chunk_headers,
)

FORM_BODY_LIMIT = 256 * 1024
PUBLIC_BODY_IDLE_SECONDS = 5
PRIVATE_BODY_IDLE_SECONDS = 15
LARGE_TEXT_FORMS = {
    "core:evidence:create",
    "phone:add_attachment",
    "phone:imessage_review",
}
AGENT_CALLBACK = "core:chat:agent_callback"


def wants_json(request):
    return request.get_preferred_type(["text/html", "application/json"]) == (
        "application/json"
    )


def product_access_response(request):
    """Return the account gate without accessing the request body."""
    match = request.resolver_match
    invitation = match is not None and match.view_name == "invitation_accept"
    if not request.user.is_authenticated or not request.user.is_active:
        if wants_json(request):
            return JsonResponse(
                {
                    "code": "authentication_required",
                    "message": "Sign in to continue.",
                },
                status=401,
            )
        if invitation:
            if limited := _check_invitation_continuation(request):
                return limited
            response = redirect("account_login")
            response.set_signed_cookie(
                INVITATION_COOKIE,
                request.path,
                max_age=INVITATION_COOKIE_AGE,
                httponly=True,
                secure=settings.SESSION_COOKIE_SECURE,
                samesite="Lax",
            )
            return response
        return redirect_to_login(request.get_full_path())
    if not has_verified_email(request.user):
        if wants_json(request):
            return JsonResponse(
                {
                    "code": "verification_required",
                    "message": "Verify your email address to open case material.",
                },
                status=403,
            )
        if invitation:
            if limited := _check_invitation_continuation(request):
                return limited
            request.session["pending_invitation_path"] = request.path
        messages.info(request, "Verify your email address to open your cases.")
        return redirect("account_email")
    if invitation:
        if request.session.get("pending_invitation_path") == request.path:
            request.session.pop("pending_invitation_path", None)
        request.clear_invitation_cookie = request.path == request.get_signed_cookie(
            INVITATION_COOKIE, default="", max_age=INVITATION_COOKIE_AGE
        )
    return None


def _check_invitation_continuation(request):
    from cases.invitations import invitation_can_resume

    if limited := consume_or_429(request, action="invitation_open"):
        return limited
    if not invitation_can_resume(request.resolver_match.kwargs["token"]):
        raise Http404("This invitation link is not valid.")
    return None


def _body_source(request):
    # Reuse allauth's configured proxy-chain policy. The connected address
    # remains the fallback when there is no valid forwarded address.
    try:
        address = get_adapter(request).get_client_ip(request)
    except PermissionDenied, ImproperlyConfigured:
        address = request.META.get("REMOTE_ADDR")
    try:
        address = ip_address(address)
    except ValueError:
        return "unknown"
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(IPv6Network((address, 64), strict=False).network_address)
    return str(address)


def product_login_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        response = product_access_response(request)
        if response is not None:
            return response
        return view(request, *args, **kwargs)

    wrapped.product_login_required = True
    return wrapped


class ProductUploadAccessMiddleware(MiddlewareMixin):
    """Authorize and bound request bodies before receiving or parsing them."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        body = getattr(request, "scope", {}).get("pandect.body")
        writes = request.method == "POST"
        multipart = writes and request.content_type == "multipart/form-data"
        match = request.resolver_match
        if match.app_name == "marketing" or match.view_name == "health":
            if request.method not in {"GET", "HEAD"}:
                return HttpResponseNotAllowed(("GET", "HEAD"))
            return None
        if request.method in {"GET", "HEAD", "OPTIONS", "TRACE"}:
            return None
        private = writes and getattr(view_func, "product_login_required", False)
        if private and (multipart or body is not None):
            if denied := product_access_response(request):
                return denied
        allow_files = (
            multipart and match.app_name == "admin" and admin_accepts_file(request)
        )
        if writes and match.view_name in TRANSFER_UPLOAD_ROUTES:
            return self.transfer_upload(request, body, match)
        if body is None:
            return None
        case_upload = multipart and match.view_name in CASE_FILE_FORMS
        large_text_form = (
            match.view_name in LARGE_TEXT_FORMS
            and request.content_type
            in {"application/x-www-form-urlencoded", "multipart/form-data"}
        )
        if case_upload or (private and "case_id" in view_kwargs):
            review_deletion = match.view_name == "cases:case_delete"
            case = get_case(
                request.user,
                view_kwargs["case_id"],
                edit=case_upload or large_text_form,
                owner=review_deletion,
                review_deletion=review_deletion,
            )
            if (
                case_upload
                and match.view_name in INSTAGRAM_UPLOAD_ROUTES
                and not instagram_upload_open(request.user, case, match)
            ):
                error = "This Instagram review has closed. Start a fresh upload."
                if wants_json(request):
                    return JsonResponse({"error": error}, status=409)
                return HttpResponse(error, status=409, content_type="text/plain")
        if case_upload:
            allow_files = True

        limit = min(FORM_BODY_LIMIT, settings.DATA_UPLOAD_MAX_MEMORY_SIZE)
        if writes and match.view_name == AGENT_CALLBACK:
            from core.evidence_chat.hosted_agent import MAX_BODY, callback_authority

            if callback_authority(request, **view_kwargs) is None:
                return HttpResponse(status=403)
            if request.content_type != "application/json":
                return HttpResponse(status=413)
            limit = min(limit, MAX_BODY)
            private = True
        elif writes and match.app_name == "admin":
            private = allow_files or admin.site.has_permission(request)
            if private:
                limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
        elif private and large_text_form:
            limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
        if allow_files:
            limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE + request_file_limit(request)
        return self.load_body(
            request, body, limit, allow_files=allow_files, private=private
        )

    def process_response(self, request, response):
        if getattr(request, "clear_invitation_cookie", False):
            response.delete_cookie(INVITATION_COOKIE, samesite="Lax")
        if claim := getattr(request, "transfer_upload_claim", None):
            from cases.transfer import release_upload

            release_upload(*claim)
        return response

    def transfer_upload(self, request, body, match):
        from cases.transfer import (
            TransferError,
            check_upload,
            claim_upload,
            upload_attempt_limit,
        )

        if request.content_type != "multipart/form-data":
            return self.transfer_rejection(
                request,
                "Choose a case package to upload.",
                status=415,
                code="package_required",
            )
        limit = request_file_limit(request)
        length = request.META.get("CONTENT_LENGTH", "")
        if length and (
            not length.isascii() or not length.isdecimal() or len(length) > 20
        ):
            return HttpResponseBadRequest()
        chunk = None
        if match.view_name == TRANSFER_UPLOAD_CHUNK:
            try:
                chunk = transfer_chunk_headers(request)
            except ValueError:
                return self.transfer_rejection(
                    request,
                    "The package upload details are invalid.",
                    status=400,
                    code="invalid_upload",
                )
            _, offset, total = chunk
            if offset < total:
                limit = min(limit, total - offset)
        limit += TRANSFER_MULTIPART_OVERHEAD
        if length and int(length) > limit:
            return self.too_large(request)
        job_id = match.kwargs["job_id"]
        try:
            token = claim_upload(
                request.user,
                job_id,
                claimed_bytes=int(length) if length else None,
                chunk=chunk,
            )
            request.transfer_upload_claim = (job_id, token)
            if body is not None and not length and chunk is None:
                job = check_upload(request.user, job_id, token)
                limit = min(
                    limit, upload_attempt_limit(job) + TRANSFER_MULTIPART_OVERHEAD
                )
        except TransferError as error:
            return self.transfer_rejection(
                request, str(error), status=409, code=error.code
            )
        if chunk is not None:
            request.transfer_chunk = chunk
        if body is not None:
            if rejected := self.admit(request, body, private=True):
                return rejected
            return self.read_body(
                request, body, limit, length, allow_files=True, private=True
            )
        return None

    def load_body(self, request, body, limit, *, allow_files, private):
        length = request.META.get("CONTENT_LENGTH", "")
        if length and (
            not length.isascii() or not length.isdecimal() or len(length) > 20
        ):
            return HttpResponseBadRequest()
        if length and int(length) > limit:
            return self.too_large(request)
        if request.method != "POST":
            return None
        if rejected := self.admit(request, body, private=private):
            return rejected
        return self.read_body(
            request, body, limit, length, allow_files=allow_files, private=private
        )

    def read_body(self, request, body, limit, length, *, allow_files, private):
        try:
            received = async_to_sync(wait_for)(
                body.load(
                    limit,
                    allow_files=allow_files,
                    idle_seconds=PRIVATE_BODY_IDLE_SECONDS
                    if private
                    else PUBLIC_BODY_IDLE_SECONDS,
                ),
                timeout=180 if private else 30,
            )
        except ConnectionAbortedError:
            return HttpResponseBadRequest()
        except TimeoutError:
            return HttpResponse(status=408)
        if received is None:
            return self.too_large(request)
        if length and int(length) != received:
            return HttpResponseBadRequest()
        body.file.seek(0)
        # Django's multipart parser needs a length even with chunked transport.
        request.META["CONTENT_LENGTH"] = str(received)
        return None

    @staticmethod
    def admit(request, body, *, private):
        user = request.user.pk if private and request.user.is_authenticated else None
        if status := body.admit(
            private=private, source=_body_source(request), user=user
        ):
            return HttpResponse(
                "The server is busy receiving requests. Try again shortly.",
                status=status,
                content_type="text/plain",
                headers={"Retry-After": "2"},
            )
        return None

    @staticmethod
    def too_large(request):
        message = "The request exceeds the configured upload limit."
        if request.resolver_match.view_name in TRANSFER_UPLOAD_ROUTES:
            return ProductUploadAccessMiddleware.transfer_rejection(
                request, message, status=413, code="file_too_large"
            )
        if wants_json(request):
            return JsonResponse(
                {"code": "file_too_large", "message": message}, status=413
            )
        return HttpResponse(message, status=413, content_type="text/plain")

    @staticmethod
    def transfer_rejection(request, message, *, status, code):
        if wants_json(request):
            return JsonResponse({"code": code, "message": message}, status=status)
        return render(
            request,
            "cases/transfer_upload_error.html",
            {
                "upload_error": message,
                "transfer_status_url": reverse(
                    "cases:transfer_status", kwargs=request.resolver_match.kwargs
                ),
            },
            status=status,
        )
