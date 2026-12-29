from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from core.models import FileEvidence

from .assignments import RESOURCE_KINDS, assess


class ImageEvidence(FileEvidence):
    width = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)]
    )
    height = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)]
    )

    class Meta(FileEvidence.Meta):
        constraints = [
            *FileEvidence.Meta.constraints,
            models.CheckConstraint(
                condition=models.Q(width__isnull=True) | models.Q(width__gt=0),
                name="evidence_image_width_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(height__isnull=True) | models.Q(height__gt=0),
                name="evidence_image_height_positive",
            ),
        ]


class AssignmentReview(models.Model):
    """One confirmed reading of two assignment accounts at an image event."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    event = models.ForeignKey(ImageEvidence, on_delete=models.CASCADE)
    schedule = models.ForeignKey(
        "text.TextEvidence", on_delete=models.CASCADE, related_name="+"
    )
    report = models.ForeignKey(
        "text.TextEvidence", on_delete=models.CASCADE, related_name="+"
    )
    kind = models.CharField(max_length=12, choices=RESOURCE_KINDS)
    resource = models.CharField(max_length=100)
    snapshot = models.JSONField()
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    current = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(schedule=models.F("report")),
                name="assignment_distinct_accounts",
            ),
            models.UniqueConstraint(
                fields=("event", "kind", "resource"),
                condition=models.Q(current=True),
                name="assignment_one_current_review",
            ),
        ]

    def __str__(self):
        return f"Assignment review {self.pk}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Save a new review to revise an assignment.")
        self.full_clean()
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        assess(self)
