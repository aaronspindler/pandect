"""Append-only selections of exact clocks and transaction cells."""

from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class TimeComparison(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    phone_call = models.ForeignKey(
        "phone.PhoneCallEvidence", null=True, blank=True, on_delete=models.CASCADE
    )
    facetime = models.ForeignKey(
        "phone.FaceTimeEvidence", null=True, blank=True, on_delete=models.CASCADE
    )
    member = models.ForeignKey("geo.VehicleTripSource", on_delete=models.CASCADE)
    result = models.ForeignKey("core.AnalysisResult", on_delete=models.CASCADE)
    rows = models.JSONField()
    timezone = models.CharField(max_length=100)
    window_minutes = models.PositiveSmallIntegerField()
    version = models.PositiveSmallIntegerField(default=1)
    fingerprint = models.CharField(max_length=64)

    class Meta:
        ordering = ("-created_at", "pk")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(phone_call__isnull=True)
                ^ models.Q(facetime__isnull=True),
                name="time_comparison_one_call",
            ),
            models.CheckConstraint(
                condition=models.Q(window_minutes__range=(0, 1440)),
                name="time_comparison_window",
            ),
            models.UniqueConstraint(
                fields=("case", "reviewed_by", "fingerprint"),
                name="time_comparison_review",
            ),
        ]

    def __str__(self):
        return f"Time comparison {self.pk}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(
                "Save another time comparison to change the selection."
            )
        self.clean()
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    @property
    def call(self):
        return self.phone_call or self.facetime

    def clean(self):
        self.checked_readings()

    def checked_readings(self, *, verified_rows=None):
        from core.evidence.time_comparison import digest, readings

        data = readings(self, verified_rows=verified_rows)
        if self.fingerprint != digest(data):
            raise ValidationError("The selected clocks or sources have changed.")
        return data
