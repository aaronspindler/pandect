"""Check durable retained evidence capacity inside the transaction that adds it."""

from pathlib import Path
from shutil import disk_usage

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.db import models

from core.usage_budget import CapacityLock, lock_capacity

GIB = 1024**3
MEDIA_LIMITS = ((16 * GIB, 10_000), (32 * GIB, 25_000), (256 * GIB, 500_000))
TEXT_LIMITS = ((GIB, 10_000), (2 * GIB, 25_000), (16 * GIB, 500_000))
MEDIA_DISK_HEADROOM = 2 * GIB
MEDIA_MODELS = (
    ("image", "ImageEvidence"),
    ("audio", "AudioEvidence"),
    ("document", "DocumentEvidence"),
    ("phone", "CallEvidenceAttachment"),
)


class EvidenceCapacityError(ValidationError):
    pass


def _lock_capacity(using, key):
    # Do not keep request or job threads waiting on a large storage write.
    if not lock_capacity(key, using=using, wait=False):
        raise EvidenceCapacityError(
            "An evidence save is in progress. Try again shortly."
        )


def _check_limits(
    record,
    using,
    sources,
    size,
    limits,
    *,
    count=1,
    message="The retained evidence storage limit has been reached.",
):
    filters = {
        "account": models.Q(uploaded_by_id=record.uploaded_by_id),
        "case": models.Q(case_id=record.case_id),
        "installation": None,
    }
    totals = {}
    for records, size_field in sources:
        usage = records.using(using).aggregate(
            **{
                key: aggregate
                for scope, condition in filters.items()
                for key, aggregate in (
                    (
                        f"{scope}_bytes",
                        models.Sum(size_field, filter=condition, default=0),
                    ),
                    (f"{scope}_count", models.Count("pk", filter=condition)),
                )
            }
        )
        for key, value in usage.items():
            totals[key] = totals.get(key, 0) + value
    for scope, (max_bytes, max_count) in zip(filters, limits, strict=True):
        if (
            totals[f"{scope}_bytes"] + size > max_bytes
            or totals[f"{scope}_count"] + count > max_count
        ):
            raise EvidenceCapacityError(message)


def check_media_disk_capacity(record):
    storage = record.file.storage
    if isinstance(storage, FileSystemStorage):
        location = Path(storage.location)
        for directory in (location, *location.parents):
            if directory.exists():
                break
        if disk_usage(directory).free < record.byte_size + MEDIA_DISK_HEADROOM:
            raise EvidenceCapacityError(
                "The private storage volume has insufficient space."
            )


def check_media_capacity(record, using):
    check_media_disk_capacity(record)
    check_retained_media_capacity([record], using)


def check_retained_media_capacity(records, using):
    """Check one publication's new files under the same transaction lock."""
    if not records:
        return
    first = records[0]
    if any(
        record.case_id != first.case_id or record.uploaded_by_id != first.uploaded_by_id
        for record in records
    ):
        raise ValueError("A media reservation requires one case and uploader.")
    _lock_capacity(using, CapacityLock.MEDIA_STORAGE)
    sources = (
        (
            apps.get_model(*identity)._base_manager.filter(byte_size__isnull=False),
            "byte_size",
        )
        for identity in MEDIA_MODELS
    )
    _check_limits(
        first,
        using,
        sources,
        sum(record.byte_size for record in records),
        MEDIA_LIMITS,
        count=len(records),
    )


def check_message_attachment_capacity(record, using):
    _lock_capacity(using, CapacityLock.MESSAGE_ATTACHMENT_STORAGE)
    check_media_disk_capacity(record)
    _check_limits(
        record,
        using,
        (
            (apps.get_model("phone", name)._base_manager.all(), "byte_size")
            for name in ("MessageImportFile", "InstagramStagedFile")
        ),
        record.byte_size,
        MEDIA_LIMITS,
        message=(
            "The staged attachment limit has been reached. "
            "Publish or clear earlier reviews before retrying."
        ),
    )


def check_text_capacity(record, using, size):
    _lock_capacity(using, CapacityLock.TEXT_STORAGE)
    byte_length = models.Func(
        "body", function="OCTET_LENGTH", output_field=models.BigIntegerField()
    )
    _check_limits(
        record, using, ((type(record)._base_manager, byte_length),), size, TEXT_LIMITS
    )
