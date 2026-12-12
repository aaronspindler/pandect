"""Keep folder uploads private until the investigator confirms their import."""

import hashlib
from datetime import timedelta
from os import SEEK_END
from pathlib import PurePosixPath

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files import File
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Sum
from django.http import Http404
from django.utils import timezone

from audio.models import AudioEvidence
from cases.models import Case
from cases.permissions import get_case
from core.analysis.automatic import start_added_evidence_analysis
from core.analysis.errors import AnalysisError
from core.analysis.operations import OPERATIONS
from core.evidence.capacity import (
    MEDIA_LIMITS,
    EvidenceCapacityError,
    check_message_attachment_capacity,
)
from core.evidence.forms import validate_file
from core.models import AnalysisRun
from core.storage import (
    canonical_bytes,
    open_private_file,
    retain_uploaded_originals,
    staged_file_upload,
)
from core.task_delivery import task
from document.models import DocumentEvidence
from image.models import ImageEvidence
from phone.message_import_file_models import MessageImportFile

REVIEW_IMAGE_LIFETIME = timedelta(hours=24)
REVIEW_ATTACHMENT_BYTES_LIMIT = MEDIA_LIMITS[0][0]
ATTACHMENT_FILE_REJECTED = "attachment_file_rejected"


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
        raise ValidationError("This review no longer accepts attachment uploads.")
    return preview, document


def upload_matches_path(upload, path):
    return upload.name == PurePosixPath(path).name


def recognized_attachment(upload, kind):
    position = upload.tell()
    try:
        upload.seek(0)
        header = upload.read(64)
    finally:
        upload.seek(position)
    # Inspect only a bounded signature here. Retained originals are decoded
    # separately, within the evidence preview and analysis limits.
    if kind != "image":
        return _recognized_media(
            header, PurePosixPath(upload.name).suffix.lower(), kind
        )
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


def _recognized_media(header, suffix, kind):
    if kind == "video":
        if suffix in {".webm", ".mkv"}:
            return header.startswith(b"\x1a\x45\xdf\xa3")
        if suffix in {".mov", ".mp4", ".m4v", ".3gp", ".3g2"}:
            return len(header) >= 12 and (
                header[4:8] == b"ftyp"
                or suffix == ".mov"
                and header[4:8] in {b"moov", b"mdat", b"wide"}
            )
        return False
    if kind != "audio":
        return False
    if suffix == ".aac":
        return header.startswith(b"ADIF") or (
            len(header) >= 7 and header[0] == 0xFF and header[1] & 0xF6 == 0xF0
        )
    if suffix == ".mp3":
        return header.startswith(b"ID3") or (
            len(header) >= 4
            and header[0] == 0xFF
            and header[1] & 0xE0 == 0xE0
            and header[1] & 0x06 != 0
        )
    if suffix in {".aif", ".aiff"}:
        return header.startswith(b"FORM") and header[8:12] in {b"AIFF", b"AIFC"}
    if suffix == ".wav":
        return header[:4] in {b"RIFF", b"RF64", b"BW64"} and header[8:12] == b"WAVE"
    if suffix == ".m4a":
        return len(header) >= 12 and header[4:8] == b"ftyp"
    signatures = {
        ".amr": (b"#!AMR\n", b"#!AMR-WB\n"),
        ".caf": b"caff",
        ".flac": b"fLaC",
        ".ogg": b"OggS",
        ".opus": b"OggS",
    }
    return suffix in signatures and header.startswith(signatures[suffix])


def update_review_files(
    actor, case_id, run_id, *, path="", upload=None, discard=False, include_state=False
):
    limit = settings.PANDECT_MAX_FILE_BYTES
    if not discard:
        try:
            validate_file(upload)
        except ValidationError as error:
            raise ValidationError(
                error.messages[0], code=ATTACHMENT_FILE_REJECTED
            ) from error
        if not upload or not 0 < upload.size <= limit:
            raise ValidationError(
                "Choose one nonempty attachment within the upload limit.",
                code=ATTACHMENT_FILE_REJECTED,
            )
    with (
        staged_file_upload(upload, limit=limit) as measurement,
        retain_uploaded_originals() as originals,
    ):
        preview, document = _editable_preview(actor, case_id, run_id)
        if discard:
            discard_review_files(preview)
            return
        require_fresh_image_review(preview)
        summary = preview.result.data.get("imessage", {})
        if path not in summary.get("image_paths", ()) or not upload_matches_path(
            upload, path
        ):
            raise ValidationError(
                "Choose the file at the exact path listed in this conversation.",
                code=ATTACHMENT_FILE_REJECTED,
            )
        if not recognized_attachment(
            upload, summary.get("media_paths", {}).get(path, "image")
        ):
            raise ValidationError(
                "The supplied file's signature does not match this attachment type.",
                code=ATTACHMENT_FILE_REJECTED,
            )
        if not measurement or not 0 < measurement[1] <= limit:
            raise ValidationError(
                "The attachment exceeds the upload limit.",
                code=ATTACHMENT_FILE_REJECTED,
            )
        digest, size = measurement
        previous = _file_queryset(preview).filter(relative_path=path).first()
        if previous:
            if previous.sha256 != digest or previous.byte_size != size:
                raise ValidationError(
                    "This path already has different bytes. "
                    "Clear the supplied files before replacing it.",
                    code=ATTACHMENT_FILE_REJECTED,
                )
        else:
            current_bytes = _file_queryset(preview).aggregate(
                size=Sum("byte_size", default=0)
            )["size"]
            if current_bytes + size > REVIEW_ATTACHMENT_BYTES_LIMIT:
                raise ValidationError(
                    "The supplied attachments exceed this review's total limit."
                )
            staged = MessageImportFile(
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
            check_message_attachment_capacity(staged, DEFAULT_DB_ALIAS)
            staged.save()
            originals.append(staged.file)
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


def publish_review_file(staged, actor, originals, *, kind):
    """Copy a staged original into the corresponding private evidence lifecycle."""
    model = {
        "image": ImageEvidence,
        "audio": AudioEvidence,
        "document": DocumentEvidence,
    }[kind]
    try:
        stream = open_private_file(staged, staged.case_id)
    except OSError as error:
        raise AnalysisError("source_unavailable") from error
    with stream:
        stream.seek(0, SEEK_END)
        if stream.tell() != staged.byte_size:
            raise AnalysisError("source_changed")
        stream.seek(0)
        evidence = model(
            case_id=staged.case_id,
            uploaded_by_id=staged.uploaded_by_id,
            title=staged.original_filename,
            file=File(stream, name=staged.original_filename),
        )
        try:
            evidence.save()
        except EvidenceCapacityError as error:
            raise AnalysisError("message_attachment_capacity") from error
        originals.append(evidence.file)
    if evidence.sha256 != staged.sha256 or evidence.byte_size != staged.byte_size:
        raise AnalysisError("source_changed")
    # Document evidence from this importer is video, which document parsers cannot read.
    if kind != "document":
        start_added_evidence_analysis(actor, staged.case_id, kind, evidence.pk)
    return evidence
