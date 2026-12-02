"""Saved screenshot reviews and the provenance of published messages."""

from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from core.parser_contract import valid_region

SCREENSHOT_APPS = (
    ("imessage", "iMessage"),
    ("whatsapp", "WhatsApp"),
    ("snapchat", "Snapchat"),
    ("instagram", "Instagram"),
    ("messenger", "Facebook Messenger"),
)


class ScreenshotImportReview(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    run = models.OneToOneField(
        "core.AnalysisRun", on_delete=models.CASCADE, related_name="screenshot_review"
    )
    revision = models.PositiveIntegerField(default=0)
    state = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Screenshot review {self.pk}"


class ScreenshotMessageContext(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    message = models.OneToOneField(
        "phone.TextMessageEvidence",
        on_delete=models.CASCADE,
        related_name="screenshot_context",
    )
    import_id = models.UUIDField(db_index=True)
    position = models.PositiveIntegerField()
    app = models.CharField(max_length=16, choices=SCREENSHOT_APPS)
    method_version = models.CharField(max_length=64)
    model = models.CharField(max_length=255, blank=True)
    estimated_date = models.DateField(null=True, blank=True)
    estimated_at = models.DateTimeField(null=True, blank=True)
    time_zone = models.CharField(max_length=64, blank=True)
    time_label = models.CharField(max_length=256, blank=True)
    time_region = models.JSONField(null=True, blank=True)
    time_source_kind = models.CharField(max_length=32, blank=True)
    time_source_id = models.UUIDField(null=True, blank=True)
    time_source_sha256 = models.CharField(max_length=64, blank=True)
    time_set_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    time_set_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        time_source_id__isnull=False,
                        estimated_date__isnull=True,
                        estimated_at__isnull=True,
                        time_source_sha256__regex=r"^[0-9a-f]{64}$",
                    )
                    & ~models.Q(time_source_kind="")
                )
                | (
                    models.Q(
                        time_source_id__isnull=True,
                        time_source_kind="",
                        time_source_sha256="",
                    )
                    & (
                        models.Q(
                            estimated_date__isnull=False, estimated_at__isnull=True
                        )
                        | models.Q(
                            estimated_date__isnull=True, estimated_at__isnull=False
                        )
                    )
                ),
                name="phone_screenshot_one_clock_basis",
            ),
        ]
        indexes = [
            # Deletion finds dependents across cases before checking their ownership.
            models.Index(
                fields=("time_source_kind", "time_source_id", "case"),
                condition=models.Q(time_source_id__isnull=False),
                name="phone_screenshot_source_clock",
            ),
        ]

    def __str__(self):
        return f"Screenshot message context {self.pk}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Published screenshot context is retained.")
        self.validate_provenance()
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def validate_provenance(self):
        if self.message.case_id != self.case_id or not self.message.recipient_id:
            raise ValidationError(
                "Screenshot context requires a direct message in this case."
            )
        if bool(self.message.occurred_at) != bool(self.time_source_id):
            raise ValidationError(
                "Only a confirmed source establishes a recorded sent time."
            )
        if self.time_region is not None and not valid_region(self.time_region):
            raise ValidationError("Choose a valid screenshot time region.")


class ScreenshotMessageSource(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    message = models.ForeignKey(
        "phone.TextMessageEvidence",
        on_delete=models.CASCADE,
        related_name="screenshot_sources",
    )
    image = models.ForeignKey("image.ImageEvidence", on_delete=models.RESTRICT)
    source_sha256 = models.CharField(max_length=64)
    position = models.PositiveIntegerField()
    region = models.JSONField()
    raw_text = models.TextField(blank=True)
    side = models.CharField(max_length=8)
    partial = models.BooleanField(default=False)

    class Meta:
        ordering = ("position", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("message", "image"), name="phone_screenshot_source_once"
            ),
            models.CheckConstraint(
                condition=models.Q(source_sha256__regex=r"^[0-9a-f]{64}$"),
                name="phone_screenshot_source_hash",
            ),
        ]

    def __str__(self):
        return f"Screenshot message source {self.pk}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Published screenshot sources are retained.")
        self.validate_provenance()
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def validate_provenance(self):
        if (
            self.message.case_id != self.case_id
            or self.image.case_id != self.case_id
            or self.image.sha256 != self.source_sha256
            or not valid_region(self.region)
        ):
            raise ValidationError("Choose a valid screenshot region from this case.")
