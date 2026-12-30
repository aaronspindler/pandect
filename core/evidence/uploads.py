"""Bound each original while streaming, before it fills temporary storage."""

from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied, TooManyFilesSent
from django.core.files.uploadhandler import FileUploadHandler, SkipFile, StopUpload
from django.utils import timezone

from accounts.verification import has_verified_email
from cases.permissions import get_case

SCREENSHOT_UPLOAD = "phone:screenshot_upload"
INSTAGRAM_SOURCE_UPLOAD = "phone:instagram_upload_source"
INSTAGRAM_MEDIA_UPLOAD = "phone:instagram_upload_media"
INSTAGRAM_UPLOAD_ROUTES = {INSTAGRAM_SOURCE_UPLOAD, INSTAGRAM_MEDIA_UPLOAD}
TRANSFER_UPLOAD = "cases:transfer_upload"
TRANSFER_UPLOAD_CHUNK = "cases:transfer_upload_chunk"
TRANSFER_UPLOAD_ROUTES = {TRANSFER_UPLOAD, TRANSFER_UPLOAD_CHUNK}
TRANSFER_MULTIPART_OVERHEAD = 65_536
TRANSFER_CHUNK_BYTES = 32 * 1024 * 1024

CASE_FILE_FORMS = {
    "core:evidence:create",
    "geo:vehicle_import_upload",
    "phone:add_attachment",
    "phone:add_voice_note",
    "phone:call_history_upload",
    "phone:imessage_upload",
    "phone:imessage_html_upload",
    "phone:imessage_image_upload",
    INSTAGRAM_SOURCE_UPLOAD,
    INSTAGRAM_MEDIA_UPLOAD,
    SCREENSHOT_UPLOAD,
}


def screenshot_file_limit():
    return min(
        settings.PANDECT_MAX_FILE_BYTES, settings.PANDECT_MAX_SCREENSHOT_FILE_BYTES
    )


def screenshot_batch_limit():
    return min(
        settings.PANDECT_MAX_SCREENSHOT_BATCH_BYTES,
        screenshot_file_limit() * settings.PANDECT_MAX_SCREENSHOT_FILES,
    )


def transfer_chunk_limit():
    return min(TRANSFER_CHUNK_BYTES, settings.PANDECT_CASE_TRANSFER_MAX_BYTES)


def transfer_chunk_headers(request):
    def byte_count(name):
        value = request.headers.get(name, "")
        if not (value.isascii() and value.isdecimal() and len(value) <= 10):
            raise ValueError("Invalid transfer byte count.")
        return int(value)

    raw_id = request.headers.get("X-Pandect-Upload-ID", "")
    if len(raw_id) != 36:
        raise ValueError("Invalid transfer upload ID.")
    upload_id = UUID(raw_id)
    total = byte_count("X-Pandect-Upload-Size")
    offset = None
    if request.method == "POST":
        offset = byte_count("X-Pandect-Upload-Offset")
    return upload_id, offset, total


def file_limit(request):
    match = request.resolver_match
    if (
        match.view_name == "core:evidence:create"
        and request.GET.get("public_source") == "telegram"
    ):
        from socialmedia.telegram import MAX_BYTES

        return min(settings.PANDECT_MAX_FILE_BYTES, MAX_BYTES)
    if match.view_name == TRANSFER_UPLOAD:
        from cases.transfer import upload_limit

        return upload_limit()
    if match.view_name == TRANSFER_UPLOAD_CHUNK:
        return transfer_chunk_limit()
    if match.view_name == SCREENSHOT_UPLOAD:
        return screenshot_file_limit()
    if match.view_name == INSTAGRAM_SOURCE_UPLOAD:
        from phone.instagram_imports import SOURCE_LIMIT

        return min(settings.PANDECT_MAX_FILE_BYTES, SOURCE_LIMIT)
    if match.view_name == "geo:vehicle_import_upload":
        from geo.vehicle_imports import MAX_BYTES

        return min(settings.PANDECT_MAX_FILE_BYTES, MAX_BYTES)
    if match.view_name in {"phone:imessage_upload", "phone:imessage_html_upload"}:
        from phone.message_csv import import_file_limit

        return import_file_limit()
    if match.view_name == "phone:call_history_upload":
        from phone.call_history import import_file_limit

        return import_file_limit()
    return settings.PANDECT_MAX_FILE_BYTES


def request_file_limit(request):
    return (
        screenshot_batch_limit()
        if request.resolver_match.view_name == SCREENSHOT_UPLOAD
        else file_limit(request)
    )


def instagram_upload_open(user, case, match):
    from phone.instagram_imports import get_review

    review = get_review(case, user, match.kwargs["review_id"])
    return review.state == "draft" and review.expires_at > timezone.now()


def admin_accepts_file(request):
    match = request.resolver_match
    model_admin = getattr(match.func, "model_admin", None)
    if not getattr(model_admin, "file_evidence", False):
        return False
    if getattr(match.func, "__wrapped__", None) != model_admin.add_view:
        return False
    # The admin add form selects its case inside the body. Its permission
    # requires at least one editable case and its case field checks the choice.
    if not (
        model_admin.admin_site.has_permission(request)
        and model_admin.has_add_permission(request)
    ):
        raise PermissionDenied
    return True


class LimitedUploadHandler(FileUploadHandler):
    file_count = 0
    total_received = 0

    def new_file(self, *args, **kwargs):
        # Public account forms also parse multipart POSTs during CSRF checks.
        # Refuse file parts there, and at any unauthorized upload entry point.
        match = self.request.resolver_match
        user = self.request.user
        if not user.is_authenticated or not user.is_active:
            raise PermissionDenied
        if match and match.app_name == "admin":
            if not user.is_staff:
                raise PermissionDenied
            if not admin_accepts_file(self.request):
                # Forged read-only originals must not replace retained files.
                # The other fields of a legitimate metadata edit still apply.
                raise SkipFile
        elif match and match.view_name in TRANSFER_UPLOAD_ROUTES:
            from cases.transfer import TransferError, check_upload

            claim = getattr(self.request, "transfer_upload_claim", None)
            job_id = match.kwargs["job_id"]
            if not claim or claim[0] != job_id:
                raise PermissionDenied
            try:
                check_upload(user, job_id, claim[1])
            except TransferError:
                raise PermissionDenied from None
        else:
            if (
                not match
                or match.view_name not in CASE_FILE_FORMS
                or not has_verified_email(user)
            ):
                raise PermissionDenied
            case = get_case(user, match.kwargs["case_id"], edit=True)
            if match.view_name in INSTAGRAM_UPLOAD_ROUTES and not instagram_upload_open(
                user, case, match
            ):
                raise PermissionDenied("This Instagram review has closed.")

        self.file_count += 1
        max_files = (
            settings.PANDECT_MAX_SCREENSHOT_FILES
            if match.view_name == SCREENSHOT_UPLOAD
            else 1
        )
        if self.file_count > max_files:
            if match.view_name == SCREENSHOT_UPLOAD:
                self.request.screenshot_upload_too_many_files = True
                raise StopUpload(connection_reset=False)
            raise TooManyFilesSent("The number of files exceeds this upload's limit.")
        super().new_file(*args, **kwargs)
        self.received = 0
        self.limit = file_limit(self.request)
        if chunk := getattr(self.request, "transfer_chunk", None):
            _, offset, total = chunk
            self.limit = min(self.limit, total - offset)
        self.total_limit = request_file_limit(self.request)
        if self.content_length and self.content_length > self.limit:
            self.request.evidence_upload_too_large = True
            raise StopUpload(connection_reset=False)

    def receive_data_chunk(self, raw_data, start):
        self.received += len(raw_data)
        self.total_received += len(raw_data)
        if self.received > self.limit or self.total_received > self.total_limit:
            self.request.evidence_upload_too_large = True
            raise StopUpload(connection_reset=False)
        return raw_data

    def file_complete(self, file_size):
        return None
