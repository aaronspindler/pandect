"""Original pages, private reviews, and case conversations from Instagram."""

from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from core.storage import original_upload_path


class InstagramThread(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    title = models.CharField(max_length=255)
    thread_path = models.CharField(max_length=1024)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.title


class InstagramSource(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    thread = models.ForeignKey(
        InstagramThread, on_delete=models.CASCADE, related_name="sources"
    )
    document = models.OneToOneField(
        "document.DocumentEvidence",
        on_delete=models.CASCADE,
        related_name="instagram_source",
    )
    page_number = models.PositiveIntegerField()
    path = models.CharField(max_length=1024)

    class Meta:
        ordering = ("page_number", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("thread", "page_number"), name="instagram_source_page_once"
            ),
            models.CheckConstraint(
                condition=models.Q(page_number__gt=0),
                name="instagram_source_page_positive",
            ),
        ]

    def __str__(self):
        return f"Instagram source {self.pk}"

    def clean(self):
        super().clean()
        if (
            self.thread_id
            and self.document_id
            and self.thread.case_id != self.document.case_id
        ):
            raise ValidationError(
                "The source page must belong to the conversation's case."
            )


class InstagramReview(models.Model):
    class State(models.TextChoices):
        DRAFT = "draft", "In review"
        QUEUED = "queued", "Publishing"
        COMPLETE = "complete", "Complete"
        CANCELLED = "cancelled", "Cancelled"
        EXPIRED = "expired", "Expired"
        FAILED = "failed", "Publication failed"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    thread = models.ForeignKey(
        InstagramThread, on_delete=models.CASCADE, null=True, blank=True
    )
    state = models.CharField(max_length=12, choices=State, default=State.DRAFT)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    retained_sources = models.JSONField(default=list)
    confirmation = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    delivery = models.ForeignKey(
        "core.TaskDelivery", on_delete=models.SET_NULL, null=True, blank=True
    )

    def __str__(self):
        return f"Instagram review {self.pk}"


class InstagramStagedFile(models.Model):
    class Kind(models.TextChoices):
        SOURCE = "source", "Source page"
        MEDIA = "media", "Attachment"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    review = models.ForeignKey(
        InstagramReview, on_delete=models.CASCADE, related_name="files"
    )
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    kind = models.CharField(max_length=6, choices=Kind)
    path = models.CharField(max_length=1024)
    file = models.FileField(upload_to=original_upload_path, max_length=500)
    byte_size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    details = models.JSONField(default=dict)
    ready = models.BooleanField(default=False)
    permanent_key = models.CharField(max_length=500, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("review", "path"), name="instagram_staged_path_once"
            )
        ]

    def __str__(self):
        return f"Instagram staged file {self.pk}"
