"""Keep folder uploads private until the investigator confirms their import."""

import hashlib
from datetime import timedelta
from pathlib import PurePosixPath

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files import File
from django.db import transaction
from django.db.models import Sum
from django.http import Http404
from django.utils import timezone

from cases.models import Case
from cases.permissions import get_case
from core.analysis.automatic import start_added_evidence_analysis
from core.analysis.errors import AnalysisError
from core.analysis.operations import OPERATIONS
from core.evidence.forms import validate_file
from core.models import AnalysisRun
from core.storage import (
    canonical_bytes,
    open_private_file,
    retain_uploaded_originals,
    staged_file_upload,
    verify_file_contents,
)
from core.task_delivery import task
from image.models import ImageEvidence
from phone.message_import_file_models import MessageImportFile

REVIEW_IMAGE_LIFETIME = timedelta(hours=24)


def image_review_expired(preview):
    return timezone.now() >= preview.created_at + REVIEW_IMAGE_LIFETIME


def require_fresh_image_review(preview):
    if image_review_expired(preview):
        raise AnalysisError("message_images_expired")


@task(log_target=("AnalysisRun", "preview_id"))
def expire_review_images(case_id, preview_id):
    """Remove only unpublished copies under this case and review."""
    with transaction.atomic():
        if not Case.objects.select_for_update().filter(pk=case_id).exists():
            return
        expired = MessageImportFile.objects.filter(
            case_id=case_id,
            preview_id=preview_id,
            preview__case_id=case_id,
            preview__parameters__source_format="html",
            preview__created_at__lte=timezone.now() - REVIEW_IMAGE_LIFETIME,
        )
        expired.delete()


def _file_queryset(preview):
    return MessageImportFile.objects.filter(
        preview=preview,
        case_id=preview.case_id,
        source_document_id=preview.inputs[0]["evidence_id"],
    ).order_by("relative_path")


def review_files(preview):
    return {row.relative_path: row for row in _file_queryset(preview)}


def attachment_manifest_sha256(preview, *, files=None):
    staged = _file_queryset(preview) if files is None else files.values()
    entries = [
        (item.relative_path, item.sha256, item.byte_size, str(item.uploaded_by_id))
        for item in staged
    ]
    return hashlib.sha256(canonical_bytes(entries)).hexdigest()


def discard_review_files(preview):
    _file_queryset(preview).delete()


def _editable_preview(actor, case_id, run_id):
    from phone.imessage_imports import preview_source

    case = get_case(actor, case_id, edit=True, lock=True)
    try:
        preview = AnalysisRun.objects.select_related("result").get(
            case=case,
            pk=run_id,
            operation="imessage_import",
            method_version=OPERATIONS["imessage_import"].version,
            parameters__phase="preview",
            parameters__source_format="html",
            status__in=("complete", "partial"),
            result__case=case,
        )
    except AnalysisRun.DoesNotExist:
        raise Http404("HTML import review not found.") from None
    document = preview_source(preview, case).item
    if (
        document.is_archived
        or AnalysisRun.objects.filter(
            case=case,
            operation="imessage_import",
            previous_run=preview,
            parameters__phase="import",
        ).exists()
    ):
        raise ValidationError("This review no longer accepts image uploads.")
    return preview, document


def _recognized_image(upload):
    position = upload.tell()
    try:
        upload.seek(0)
        header = upload.read(64)
    finally:
        upload.seek(position)
    # Inspect a bounded signature only. Pixel decoding stays in the isolated
    # preview parser; a signature is not proof of file integrity or content.
    if header.startswith(
        (
            b"\xff\xd8\xff",
            b"\x89PNG\r\n\x1a\n",
            b"GIF87a",
            b"GIF89a",
            b"BM",
            b"II*\x00",
            b"MM\x00*",
            b"II+\x00",
            b"MM\x00+",
        )
    ):
        return True
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return True
    if header[4:8] == b"ftyp":
        image_brands = {
            b"avif",
            b"avis",
            b"heic",
            b"heix",
            b"hevc",
            b"hevx",
            b"heim",
            b"heis",
            b"mif1",
            b"msf1",
        }
        box_size = min(int.from_bytes(header[:4]), len(header))
        brands = {
            header[8:12],
            *(header[i : i + 4] for i in range(16, box_size - 3, 4)),
        }
        return bool(brands & image_brands)
    return False


def update_review_files(
    actor, case_id, run_id, *, path="", upload=None, discard=False, include_state=False
):
    limit = settings.PANDECT_MAX_FILE_BYTES
    if not discard:
        validate_file(upload)
        if not upload or not 0 < upload.size <= limit:
            raise ValidationError("Choose one nonempty image within the upload limit.")
    with (
        staged_file_upload(upload, limit=limit) as measurement,
        retain_uploaded_originals() as originals,
    ):
        preview, document = _editable_preview(actor, case_id, run_id)
        if discard:
            discard_review_files(preview)
            return
        require_fresh_image_review(preview)
        allowed = preview.result.data.get("imessage", {}).get("image_paths", ())
        if path not in allowed or upload.name != PurePosixPath(path).name:
            raise ValidationError(
                "Choose the file at the exact path listed in this conversation."
            )
        if not _recognized_image(upload):
            raise ValidationError(
                "The supplied file does not have a recognized image signature."
            )
        digest, size = measurement
        if not 0 < size <= limit:
            raise ValidationError("The image exceeds the upload limit.")
        previous = _file_queryset(preview).filter(relative_path=path).first()
        if previous:
            if previous.sha256 != digest or previous.byte_size != size:
                raise ValidationError(
                    "This path already has different bytes. "
                    "Clear the supplied files before replacing it."
                )
        else:
            current_bytes = _file_queryset(preview).aggregate(
                size=Sum("byte_size", default=0)
            )["size"]
            if current_bytes + size > limit:
                raise ValidationError(
                    "The supplied images exceed the total image limit for this review."
                )
            image = MessageImportFile(
                case_id=case_id,
                preview=preview,
                source_document=document,
                relative_path=path,
                sha256=digest,
                byte_size=size,
                uploaded_by=actor,
                original_filename=upload.name,
                file=upload,
            )
            image.save()
            originals.append(image.file)
            if current_bytes == 0:
                expiry = preview.created_at + REVIEW_IMAGE_LIFETIME
                expire_review_images.using(run_after=expiry).enqueue(
                    str(case_id), str(run_id)
                )
        if include_state:
            return {
                "manifest": attachment_manifest_sha256(preview),
                "count": _file_queryset(preview).count(),
            }


def publish_review_image(staged, actor, originals):
    """Copy one verified staged original into the normal private image lifecycle."""
    verify_file_contents(staged, staged.case_id)
    with open_private_file(staged, staged.case_id) as stream:
        image = ImageEvidence(
            case_id=staged.case_id,
            uploaded_by_id=staged.uploaded_by_id,
            title=staged.original_filename,
            file=File(stream, name=staged.original_filename),
        )
        image.save()
        originals.append(image.file)
    if image.sha256 != staged.sha256 or image.byte_size != staged.byte_size:
        raise AnalysisError("source_changed")
    start_added_evidence_analysis(actor, staged.case_id, "image", image.pk)
    return image
