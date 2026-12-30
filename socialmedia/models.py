from uuid import uuid4

from django.conf import settings
from django.db import models
from django.utils import timezone


class SocialAccount(models.Model):
    """A reported platform and username associated with a person."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    person = models.ForeignKey(
        "people.Person", on_delete=models.CASCADE, related_name="social_accounts"
    )
    platform = models.CharField(max_length=80)
    username = models.CharField(max_length=150)
    source = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("platform", "username", "pk")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(platform__regex=r"\S", username__regex=r"\S"),
                name="people_social_account_details_present",
            ),
            models.UniqueConstraint(
                fields=("person", "platform", "username"),
                name="people_social_account_unique",
            ),
        ]

    def __str__(self):
        return f"{self.platform} · {self.username}"


class SherlockScanStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    COMPLETE = "complete", "Complete"
    FAILED = "failed", "Failed"


class SherlockScan(models.Model):
    """One attempt to check a literal username for a case person."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    person = models.ForeignKey(
        "people.Person", on_delete=models.CASCADE, related_name="sherlock_scans"
    )
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    username = models.CharField(max_length=150)
    status = models.CharField(
        max_length=8, choices=SherlockScanStatus, default=SherlockScanStatus.QUEUED
    )
    sherlock_version = models.CharField(max_length=64, blank=True)
    catalogue = models.CharField(max_length=64, blank=True)
    error_code = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(
                fields=("person", "username"),
                condition=models.Q(
                    status__in=(SherlockScanStatus.QUEUED, SherlockScanStatus.RUNNING)
                ),
                name="socialmedia_active_sherlock_scan_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=SherlockScanStatus.values),
                name="socialmedia_sherlock_scan_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(
                        status__in=(
                            SherlockScanStatus.QUEUED,
                            SherlockScanStatus.RUNNING,
                        )
                    )
                    | models.Q(expires_at__isnull=False)
                ),
                name="socialmedia_active_sherlock_scan_expiry",
            ),
        ]
        indexes = [
            models.Index(
                fields=("person", "-created_at"), name="social_sherlock_person_date"
            ),
        ]

    def __str__(self):
        return f"Sherlock scan {self.pk}"


class SherlockDecision(models.TextChoices):
    PENDING = "pending", "Needs review"
    ATTACHED = "attached", "Attached"
    DISMISSED = "dismissed", "Dismissed"


class SherlockCandidate(models.Model):
    """A person-scoped URL found by Sherlock, with a current review state."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    person = models.ForeignKey(
        "people.Person", on_delete=models.CASCADE, related_name="sherlock_candidates"
    )
    site = models.CharField(max_length=80)
    username = models.CharField(max_length=150)
    profile_url = models.URLField(max_length=600)
    status = models.CharField(
        max_length=9, choices=SherlockDecision, default=SherlockDecision.PENDING
    )
    social_account = models.ForeignKey(
        SocialAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sherlock_candidates",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("person", "site", "profile_url"),
                name="socialmedia_sherlock_candidate_unique",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status__in=SherlockDecision.values)
                    & (
                        models.Q(social_account__isnull=True)
                        | models.Q(status=SherlockDecision.ATTACHED)
                    )
                ),
                name="socialmedia_sherlock_candidate_state",
            ),
        ]

    def __str__(self):
        return f"Sherlock profile {self.pk}"


class SherlockSiteStatus(models.TextChoices):
    FOUND = "found", "Found"
    NOT_FOUND = "not_found", "No match"
    SKIPPED = "skipped", "Skipped"
    BLOCKED = "blocked", "Blocked"
    FAILED = "failed", "Failed"


class SherlockSiteResult(models.Model):
    """An observation from one site during one scan."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    scan = models.ForeignKey(
        SherlockScan, on_delete=models.CASCADE, related_name="site_results"
    )
    site = models.CharField(max_length=80)
    status = models.CharField(max_length=9, choices=SherlockSiteStatus)
    candidate = models.ForeignKey(
        SherlockCandidate,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="site_results",
    )
    is_new = models.BooleanField(default=False)

    class Meta:
        ordering = ("site", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("scan", "site"), name="socialmedia_sherlock_scan_site_unique"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status=SherlockSiteStatus.FOUND, candidate__isnull=False)
                    | models.Q(
                        status__in=SherlockSiteStatus.values[1:],
                        candidate__isnull=True,
                        is_new=False,
                    )
                ),
                name="socialmedia_sherlock_site_candidate_state",
            ),
        ]

    def __str__(self):
        return f"Sherlock site result {self.pk}"


class SherlockReview(models.Model):
    """An investigator's decision and the optional case evidence they cited."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    candidate = models.ForeignKey(
        SherlockCandidate, on_delete=models.CASCADE, related_name="reviews"
    )
    scan = models.ForeignKey(SherlockScan, on_delete=models.CASCADE)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reviewed_at = models.DateTimeField(auto_now_add=True)
    decision = models.CharField(max_length=9, choices=SherlockDecision)
    evidence_kind = models.CharField(max_length=32, blank=True)
    evidence_id = models.UUIDField(null=True, blank=True)
    evidence_title = models.CharField(max_length=255, blank=True)
    evidence_sha256 = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ("-reviewed_at", "-pk")
        indexes = [
            models.Index(
                fields=("evidence_kind", "evidence_id"), name="social_sherlock_evidence"
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(decision__in=SherlockDecision.values)
                    & (
                        models.Q(
                            evidence_id__isnull=True,
                            evidence_kind="",
                            evidence_title="",
                            evidence_sha256="",
                        )
                        | (
                            models.Q(
                                decision=SherlockDecision.ATTACHED,
                                evidence_id__isnull=False,
                            )
                            & ~models.Q(evidence_kind="")
                        )
                    )
                ),
                name="socialmedia_sherlock_review_state_valid",
            ),
        ]

    def __str__(self):
        return f"Sherlock review {self.pk}"


class PublicCapture(models.Model):
    """Attribution visible at intake, separate from any profile decision."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    hit = models.ForeignKey(
        SherlockSiteResult,
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="captures",
    )
    text = models.OneToOneField(
        "text.TextEvidence", on_delete=models.CASCADE, null=True
    )
    image = models.OneToOneField(
        "image.ImageEvidence", on_delete=models.CASCADE, null=True
    )
    document = models.OneToOneField(
        "document.DocumentEvidence", on_delete=models.CASCADE, null=True
    )
    source_url = models.URLField(max_length=2048)
    collected_at = models.DateTimeField()
    claimed_author = models.CharField(max_length=255, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        text__isnull=False, image__isnull=True, document__isnull=True
                    )
                    | models.Q(
                        text__isnull=True, image__isnull=False, document__isnull=True
                    )
                    | models.Q(
                        text__isnull=True, image__isnull=True, document__isnull=False
                    )
                ),
                name="public_capture_one_original",
            )
        ]

    def __str__(self):
        return f"Public capture {self.pk}"


class TelegramReview(models.Model):
    """One investigator decision on an exact occurrence in a retained export."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    capture = models.ForeignKey(PublicCapture, on_delete=models.CASCADE)
    source_row = models.PositiveIntegerField()
    channel_id = models.PositiveBigIntegerField()
    post_id = models.PositiveBigIntegerField()
    revision = models.PositiveIntegerField()
    person = models.ForeignKey(
        "people.Person", on_delete=models.RESTRICT, null=True, blank=True
    )
    reason = models.CharField(max_length=500)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reviewed_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("capture", "source_row", "revision"),
                name="telegram_source_decision_once",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source_row__gt=0,
                    revision__gt=0,
                    channel_id__gt=0,
                    post_id__gt=0,
                    reason__regex=r"\S",
                ),
                name="telegram_review_details",
            ),
        ]

    def __str__(self):
        return f"Telegram review {self.pk}"
