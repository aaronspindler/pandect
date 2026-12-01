"""Authentication gate for investigator views, including enhanced uploads."""

from asyncio import wait_for
from functools import wraps

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth.views import redirect_to_login
from django.http import (
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.deprecation import MiddlewareMixin

from accounts.verification import has_verified_email
from cases.permissions import get_case
from core.evidence.uploads import (
    CASE_FILE_FORMS,
    TRANSFER_MULTIPART_OVERHEAD,
    TRANSFER_UPLOAD_CHUNK,
    TRANSFER_UPLOAD_ROUTES,
    admin_accepts_file,
    request_file_limit,
    transfer_chunk_headers,
)

FORM_BODY_LIMIT = 256 * 1024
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
    invitation = request.path.startswith("/invitations/")
    if not request.user.is_authenticated or not request.user.is_active:
        if invitation:
            request.session["pending_invitation_path"] = request.path
        if wants_json(request):
            return JsonResponse(
                {
                    "code": "authentication_required",
                    "message": "Sign in to continue.",
                },
                status=401,
            )
        if invitation:
            return redirect("account_login")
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
            request.session["pending_invitation_path"] = request.path
        messages.info(request, "Verify your email address to open your cases.")
        return redirect("account_email")
    if request.session.get("pending_invitation_path") == request.path:
        request.session.pop("pending_invitation_path", None)
    return None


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
        if multipart and match.view_name in CASE_FILE_FORMS:
            get_case(request.user, view_kwargs["case_id"], edit=True)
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
        elif private and not allow_files and match.view_name in LARGE_TEXT_FORMS:
            if request.content_type in {
                "application/x-www-form-urlencoded",
                "multipart/form-data",
            }:
                get_case(request.user, view_kwargs["case_id"], edit=True)
                limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
        if allow_files:
            limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE + request_file_limit(match)
        return self.load_body(
            request, body, limit, allow_files=allow_files, private=private
        )

    def process_response(self, request, response):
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
        limit = request_file_limit(match)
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
        if body is not None and not body.admit(private=True):
            return self.busy()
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
        if not body.admit(private=private):
            return self.busy()
        return self.read_body(
            request, body, limit, length, allow_files=allow_files, private=private
        )

    def read_body(self, request, body, limit, length, *, allow_files, private):
        try:
            received = async_to_sync(wait_for)(
                body.load(limit, allow_files=allow_files),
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
    def busy():
        return HttpResponse(
            "The server is busy receiving requests. Try again shortly.",
            status=503,
            content_type="text/plain",
            headers={"Retry-After": "2"},
        )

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
