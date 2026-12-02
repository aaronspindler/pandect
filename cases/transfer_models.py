"""Private worker attempts and durable receipts for case transfer."""

from uuid import uuid4

from django.conf import settings
from django.db import models


class CaseTransfer(models.Model):
    class Direction(models.TextChoices):
        EXPORT = "export", "Export"
        IMPORT = "import", "Import"

    class Status(models.TextChoices):
        AWAITING_UPLOAD = "awaiting_upload", "Choose package"
        AWAITING_CODE = "awaiting_code", "Unlock package"
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Working"
        READY = "ready", "Ready"
        PUBLISHING = "publishing", "Importing"
        COMPLETE = "complete", "Complete"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    case = models.ForeignKey(
        "cases.Case", on_delete=models.SET_NULL, null=True, blank=True
    )
    direction = models.CharField(max_length=6, choices=Direction)
    status = models.CharField(max_length=16, choices=Status)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    bytes = models.PositiveBigIntegerField(default=0)
    reservation = models.PositiveBigIntegerField(default=0)
    error = models.CharField(max_length=16, blank=True)
    recipient = models.CharField(max_length=62, blank=True)
    wrapped_code = models.BinaryField(blank=True, default=b"")
    upload_token = models.UUIDField(null=True, blank=True)
    upload_until = models.DateTimeField(null=True, blank=True)
    expected_upload_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    input_generation = models.UUIDField(null=True, blank=True)
    verify_generation = models.UUIDField(null=True, blank=True)
    generation = models.UUIDField(null=True, blank=True)
    manifest = models.JSONField(default=dict)
    reviewed_omissions = models.JSONField(default=dict)
    digest = models.CharField(max_length=64, blank=True)
    package_sha256 = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )
    name = models.CharField(max_length=255, blank=True)
    final_keys = models.JSONField(default=list)
    result_case_id = models.UUIDField(null=True, blank=True)

    def __str__(self):
        return f"Case transfer {self.pk}"

    @property
    def error_message(self):
        from .transfer_archive import TransferError

        return TransferError.messages.get(self.error, "")

    @property
    def omissions_changed(self):
        return self.manifest.get("omissions", {}) != self.reviewed_omissions

    @property
    def receipt(self):
        if self.result_case_id:
            return CaseTransferReceipt.objects.filter(
                case_id=self.result_case_id, actor_id=self.actor_id, digest=self.digest
            ).first()
        return None


class CaseTransferReceipt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.OneToOneField("cases.Case", on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    digest = models.CharField(max_length=64)
    manifest = models.JSONField(default=dict)
    snapshot_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("actor", "digest"), name="cases_transfer_unique_actor_digest"
            ),
        ]

    def __str__(self):
        return f"Case import receipt {self.pk}"


class CaseTransferDeletion(models.Model):
    """Short-lived fence for packages whose case ID is not decoded yet."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case_id = models.UUIDField(unique=True)
    deleted_at = models.DateTimeField(db_index=True)

    def __str__(self):
        return f"Case transfer deletion {self.pk}"
