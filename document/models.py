from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from core.models import FileEvidence

from .travel_manifest import MAX_BYTES, MAX_ROWS, VERSION, validate_rows


class DocumentEvidence(FileEvidence):
    page_count = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)]
    )

    class Meta(FileEvidence.Meta):
        constraints = [
            *FileEvidence.Meta.constraints,
            models.CheckConstraint(
                condition=models.Q(page_count__isnull=True)
                | models.Q(page_count__gt=0),
                name="evidence_document_pages_positive",
            ),
        ]


class TravelManifest(models.Model):
    """One atomic review of the rows of a retained document."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    document = models.OneToOneField(DocumentEvidence, on_delete=models.CASCADE)
    source_sha256 = models.CharField(max_length=64)
    profile = models.CharField(max_length=40, default=VERSION)
    rows = models.JSONField()
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self._meta.verbose_name.capitalize()} {self.pk}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("A published travel manifest cannot be changed.")
        self.full_clean()
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        source = self.document
        if (
            self.case_id != source.case_id
            or self.source_sha256 != source.sha256
            or source.byte_size > MAX_BYTES
            or not source.original_filename.lower().endswith(".csv")
            or self.profile != VERSION
        ):
            raise ValidationError("The review needs its original case and CSV.")
        if (self.created_at or timezone.now()) < source.created_at:
            raise ValidationError("The review cannot precede the retained document.")
        validate_rows(self.rows)


class TravelerLink(models.Model):
    """Reviewer-selected person, separate from the literal name in the CSV."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    manifest = models.ForeignKey(
        TravelManifest, on_delete=models.CASCADE, related_name="links"
    )
    source_row = models.PositiveSmallIntegerField()
    person = models.ForeignKey("people.Person", on_delete=models.RESTRICT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("manifest", "source_row"), name="one_person_per_manifest_row"
            ),
            models.CheckConstraint(
                condition=models.Q(source_row__range=(2, MAX_ROWS + 1)),
                name="manifest_data_row_number",
            ),
        ]

    def __str__(self):
        return f"{self._meta.verbose_name.capitalize()} {self.pk}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("A published traveler link cannot be changed.")
        self.full_clean()
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if (
            self.person.case_id != self.manifest.case_id
            or self.manifest.document.case_id != self.manifest.case_id
            or not 2 <= self.source_row <= len(self.manifest.rows) + 1
            or self.manifest.rows[self.source_row - 2]["status"] != "Included"
        ):
            raise ValidationError("Link a case person to an included row.")
        if self.person.created_at > self.manifest.created_at:
            raise ValidationError("The person must exist at the time of review.")
