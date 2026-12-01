"""Case-private assessment of local geocoder results used by trip maps."""

from uuid import uuid4

from django.conf import settings
from django.db import models


class TripAddressAssessment(models.Model):
    class Outcome(models.TextChoices):
        CLEAR = "clear", "Address estimate"
        FLAGGED = "flagged", "Flagged address estimate"
        UNMAPPED = "unmapped", "Address needs review"
        FAILED = "failed", "Address lookup failed"
        QUEUED = "queued", "Checking a corrected address"

    class Reason(models.TextChoices):
        CLEAR = "clear", "The civic address matches."
        POSTAL_CHECKED = "postal_checked", "The register corroborates the postal code."
        ADDRESS_UNSUPPORTED = "address_unsupported", "Address format needs review."
        ADDRESS_DISAGREES = "address_disagrees", "The returned civic address differs."
        LOCATION_UNCERTAIN = "location_uncertain", "Location precision needs review."
        LOCATION_AMBIGUOUS = "location_ambiguous", "More than one location may match."
        REGISTER_UNAVAILABLE = (
            "register_unavailable",
            "The local address register is unavailable.",
        )
        REGISTER_NO_MATCH = (
            "register_no_match",
            "No matching address in the local register.",
        )
        REGISTER_AMBIGUOUS = (
            "register_ambiguous",
            "The local register does not give a unique match.",
        )
        REGISTER_POSITION = (
            "register_position",
            "The local register gives a civic address point.",
        )
        REGISTER_POSITION_CONFLICT = (
            "register_position_conflict",
            "The register and geocoder disagree on the address point.",
        )
        REGISTER_POSTAL_UNRESOLVED = (
            "register_postal_unresolved",
            "The local register could not confirm the postal code.",
        )
        POSTAL_DISAGREES = (
            "postal_disagrees",
            "The local register gives a different postal code.",
        )
        RETRY_NO_MATCH = (
            "retry_no_match",
            "Postal code checked. No map location was found.",
        )
        RETRY_PENDING = (
            "retry_pending",
            "Checking the address returned by the local register.",
        )
        RETRY_INTERRUPTED = (
            "retry_interrupted",
            "The corrected lookup was interrupted. Its outcome is unknown.",
        )
        RETRY_ALREADY_USED = (
            "retry_already_used",
            "The register changed after the automatic retry was used.",
        )
        LOOKUP_FAILED = (
            "lookup_failed",
            "The private geocoder could not complete the lookup.",
        )
        ACCESS_CHANGED = (
            "access_changed",
            "Access or lookup settings changed before the check finished.",
        )

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    lookup = models.ForeignKey("core.AnalysisResult", on_delete=models.CASCADE)
    finding_index = models.PositiveIntegerField()
    method_version = models.CharField(max_length=32)
    register_revision = models.CharField(max_length=128, blank=True)
    outcome = models.CharField(max_length=16, choices=Outcome)
    reason = models.CharField(max_length=32, choices=Reason)
    position = models.JSONField(null=True)
    attribution = models.CharField(max_length=4000, blank=True)
    details = models.JSONField(default=dict)
    retry_attempted_at = models.DateTimeField(null=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="reviewed_trip_addresses",
    )
    reviewed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=(
                    "lookup",
                    "finding_index",
                    "method_version",
                    "register_revision",
                ),
                name="geo_trip_address_assessment_version",
            )
        ]
        indexes = [models.Index(fields=("case", "outcome", "reviewed_at"))]

    def __str__(self):
        return f"Trip address assessment {self.pk}"


class TripAddressAssessmentSource(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    assessment = models.ForeignKey(
        TripAddressAssessment, on_delete=models.CASCADE, related_name="sources"
    )
    observation = models.ForeignKey(
        "geo.VehicleLocationEvidence", on_delete=models.CASCADE
    )
    sha256 = models.CharField(max_length=64, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("assessment", "observation"),
                name="geo_trip_address_source_once",
            )
        ]

    def __str__(self):
        return f"Trip address assessment source {self.pk}"
