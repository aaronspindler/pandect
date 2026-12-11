"""Group HTML reviews for one shared attachments folder."""

from uuid import UUID, uuid5

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import F, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from cases.permissions import case_context, get_case_with_role
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.operations import OPERATIONS
from core.evidence.navigation import import_intake_url
from core.models import AnalysisRun
from document.models import DocumentEvidence
from phone.imessage_imports import preview_source
from phone.import_navigation import import_back, import_origin
from phone.message_import_files import (
    attachment_manifest_sha256,
    image_review_expired,
    review_files,
)
from ui.live import render_live

MAX_HTML_BATCH_CONVERSATIONS = 64
_BATCH_SALT = "phone.html-message-review-batch"
_PENDING = {"queued", "running"}
_PREPARED = {"complete", "partial"}


def html_batch_submission(actor, values, position):
    if (
        len(position) > 2
        or not position.isascii()
        or not position.isdecimal()
        or int(position) >= MAX_HTML_BATCH_CONVERSATIONS
        or not values.get("file")
    ):
        raise ValidationError(
            "Choose an HTML file within the conversation selection limit."
        )
    index = int(position)
    batch_id = values["submission_id"]
    values["submission_id"] = uuid5(batch_id, f"html-conversation-{index}")
    return {"id": str(batch_id), "uploader": str(actor.pk), "index": index}


def html_batch_url(case_id, preview, *, query=None):
    batch = preview.parameters.get("html_batch")
    if not batch:
        return ""
    token = signing.Signer(salt=_BATCH_SALT).sign_object(
        [str(case_id), batch["id"], batch["uploader"]]
    )
    return reverse("phone:imessage_html_batch", args=(case_id, token), query=query)


def html_manifest_url(case_id, run_id):
    return reverse("phone:imessage_html_manifest", args=(case_id, run_id))


def _html_runs(case):
    return AnalysisRun.objects.filter(
        case=case, operation="imessage_import", parameters__source_format="html"
    ).filter(Q(previous_run__isnull=True) | Q(previous_run__case=case))


def _import_runs(case, previews):
    return _html_runs(case).filter(
        parameters__phase="import",
        parameters__preview_run_id__in=[str(preview.pk) for preview in previews],
    )


def _status(preview, final, *, can_review):
    if final:
        if final.status in _PENDING:
            return "importing"
        if final.status in _PREPARED:
            return "imported"
        return "unavailable"
    if preview.status in _PENDING:
        return "preparing"
    return "ready" if can_review else "unavailable"


@product_login_required
@require_safe
@never_cache
def imessage_html_batch(request, case_id, token):
    case, _ = get_case_with_role(request.user, case_id)
    try:
        if len(token) > 256:
            raise signing.BadSignature
        selected_case, batch_id, uploader_id = signing.Signer(
            salt=_BATCH_SALT
        ).unsign_object(token)
    except signing.BadSignature:
        raise Http404("HTML conversation batch not found.") from None
    if selected_case != str(case.pk):
        raise Http404("HTML conversation batch not found.")
    by_index = {}
    for run in (
        _html_runs(case)
        .filter(
            parameters__contains={
                "phase": "preview",
                "html_batch": {"id": batch_id, "uploader": uploader_id},
            }
        )
        .annotate(
            ready_rows=F("result__data__metrics__ready_rows"),
            has_paths=F("result__data__imessage__image_paths__0"),
            result_case=F("result__case_id"),
        )
    ):
        # Retries retain the batch position and the latest attempt is shown.
        by_index.setdefault(run.parameters["html_batch"]["index"], run)
    if not by_index:
        raise Http404("HTML conversation batch not found.")
    previews = [by_index[index] for index in sorted(by_index)]
    documents = DocumentEvidence.objects.filter(case=case).in_bulk(
        [run.inputs[0]["evidence_id"] for run in previews]
    )
    final_runs = {}
    for run in _import_runs(case, previews):
        final_runs.setdefault(run.parameters["preview_run_id"], run)
    reviews = []
    origin = import_origin(request)
    for preview in previews:
        selection = preview.inputs[0]
        document = documents.get(UUID(selection["evidence_id"]))
        status = _status(
            preview,
            final_runs.get(str(preview.pk)),
            can_review=(
                document
                and not document.is_archived
                and document.sha256 == selection["sha256"]
                and preview.method_version == OPERATIONS["imessage_import"].version
                and preview.status in _PREPARED
                and preview.result_case == case.pk
                and preview.ready_rows
                and not (preview.has_paths and image_review_expired(preview))
            ),
        )
        reviews.append(
            {
                "name": document.original_filename if document else "Conversation HTML",
                "review_url": reverse(
                    "phone:imessage_review", args=(case.pk, preview.pk), query=origin
                ),
                "manifest_url": html_manifest_url(case.pk, preview.pk),
                "status": status,
            }
        )
    return render_live(
        request,
        "phone/imessage_html_batch.html",
        case_context(case, request.user)
        | {
            "nav_section": "evidence",
            "back_url": import_intake_url(request, case.pk),
            **import_back(request, case.pk),
            "batch_reviews": reviews,
            "batch_pending": any(
                review["status"] in {"preparing", "importing"} for review in reviews
            ),
            "attachment_file_limit": settings.PANDECT_MAX_FILE_BYTES,
        },
    )


@product_login_required
@require_safe
@never_cache
def imessage_html_manifest(request, case_id, run_id):
    case, role = get_case_with_role(request.user, case_id)
    preview = get_object_or_404(
        _html_runs(case).filter(parameters__phase="preview").select_related("result"),
        pk=run_id,
    )
    final = _import_runs(case, [preview]).first()
    error = ""
    can_review = False
    paths = []
    if (
        final is None
        and preview.status in _PREPARED
        and preview.method_version == OPERATIONS["imessage_import"].version
        and hasattr(preview, "result")
        and preview.result.case_id == case.pk
    ):
        data = preview.result.data
        paths = data.get("imessage", {}).get("image_paths", [])
        try:
            document = preview_source(preview, case).item
            if document.is_archived:
                raise AnalysisError("source_archived")
            if paths and image_review_expired(preview):
                raise AnalysisError("message_images_expired")
        except AnalysisError as exc:
            error = error_message(exc.code)
        else:
            can_review = bool(data.get("metrics", {}).get("ready_rows"))
    status = _status(preview, final, can_review=can_review)
    can_upload = can_review and role in {"owner", "editor"}
    staged = review_files(preview) if can_upload else {}
    failure = (final or preview).error_code
    return JsonResponse(
        {
            "status": status,
            "paths": paths if can_upload else [],
            "supplied": list(staged),
            "manifest": attachment_manifest_sha256(preview, files=staged)
            if can_upload
            else "",
            "upload_url": reverse(
                "phone:imessage_image_upload", args=(case.pk, preview.pk)
            )
            if can_upload
            else "",
            "error": error or (error_message(failure) if failure else ""),
        }
    )
