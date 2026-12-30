from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Lower, Upper
from django.utils import timezone

from .transfer_models import CaseTransfer as CaseTransfer
from .transfer_models import CaseTransferDeletion as CaseTransferDeletion
from .transfer_models import CaseTransferReceipt as CaseTransferReceipt


class Case(models.Model):
    """The root investigation record and boundary for future case material."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_cases",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    name = models.CharField(max_length=255, default="")
    description = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    reporting_timezone = models.CharField(
        max_length=100, blank=True, default="", editable=False
    )
    daily_reports_enabled = models.BooleanField(
        default=False, db_default=False, editable=False
    )
    automatic_message_leads_enabled = models.BooleanField(
        default=False, db_default=False, editable=False
    )
    external_analysis_approval = models.JSONField(
        default=dict, blank=True, editable=False
    )
    external_analysis_models = models.JSONField(
        default=dict, db_default={}, blank=True, editable=False
    )
    external_analysis_efforts = models.JSONField(
        default=dict, db_default={}, blank=True, editable=False
    )
    external_ai_enabled = models.BooleanField(
        default=True, db_default=True, editable=False
    )
    external_ai_revision = models.UUIDField(default=uuid4, editable=False)
    # A confirmed deletion survives cleanup and blocks automatic re-creation.
    search_index_deleted = models.BooleanField(
        default=False, db_default=False, editable=False
    )
    deletion_requested_at = models.DateTimeField(null=True, editable=False)
    deletion_error = models.CharField(
        max_length=16, blank=True, default="", db_default="", editable=False
    )
    additional_users = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="CaseMembership",
        related_name="shared_cases",
        blank=True,
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(name__regex=r"\S"),
                name="cases_case_name_present",
            ),
        ]

    def __str__(self):
        return self.name or f"Case #{self.pk}"

    def save(self, *args, **kwargs):
        if self._state.adding and not self.name.strip():
            self.name = f"Case #{self.pk}"
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"updated_at"}
        super().save(*args, **kwargs)


class FollowUp(models.Model):
    """The gap and original scope stay fixed across every handoff."""

    class Gap(models.TextChoices):
        MISSING = "missing", "Missing material"
        CONFLICT = "conflict", "Conflicting matches"
        UNCERTAIN = "uncertain", "Unclear detail"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="follow_ups")
    question = models.CharField(max_length=200)
    gap = models.CharField(max_length=10, choices=Gap)
    sources = models.JSONField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(question__regex=r"\S")
                & models.Q(gap__in=("missing", "conflict", "uncertain"))
                & ~models.Q(sources={}),
                name="case_follow_up_gap",
            ),
        ]

    def __str__(self):
        return f"Follow-up {self.pk}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("A confirmed gap keeps its original scope.")
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)


class FollowUpChange(models.Model):
    """Each entry attributes the full assignment and state to one investigator."""

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        RESOLVED = "resolved", "Resolved"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    task = models.ForeignKey(FollowUp, on_delete=models.CASCADE, related_name="changes")
    number = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    due_on = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=8, choices=Status, default=Status.OPEN)
    sources = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["task", "number"], name="case_follow_up_change_number"
            ),
            models.CheckConstraint(
                condition=models.Q(number__gte=1, status="open", sources={})
                | models.Q(number__gte=2, status="resolved"),
                name="case_follow_up_change_state",
            ),
        ]

    def __str__(self):
        return f"Follow-up {self.task_id} · Change {self.number}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Save a new change to this follow-up.")
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)


class BriefRevision(models.Model):
    """A private investigator draft, optionally issued after disclosure review."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey(
        Case, on_delete=models.CASCADE, related_name="brief_revisions"
    )
    brief_id = models.UUIDField(default=uuid4, editable=False)
    number = models.PositiveIntegerField()
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True)
    title = models.CharField(max_length=160)
    cutoff = models.DateField()
    conclusion = models.TextField(max_length=6000)
    questions = models.TextField(max_length=3000, blank=True)
    exhibits = models.JSONField(default=list)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["case", "brief_id", "number"], name="case_brief_revision_number"
            ),
            models.CheckConstraint(
                condition=models.Q(number__gte=1), name="case_brief_positive_revision"
            ),
            models.CheckConstraint(
                condition=models.Q(reviewed_at__isnull=True, reviewed_by__isnull=True)
                | models.Q(reviewed_at__isnull=False, reviewed_by__isnull=False),
                name="case_brief_review_attribution",
            ),
        ]

    def __str__(self):
        return f"Case brief {self.brief_id} · Revision {self.number}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Save changes as a new brief revision.")
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)


class CaseActivity(models.Model):
    """Committed collection revisions. Domain writes advance these in PostgreSQL."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.OneToOneField(Case, related_name="activity", on_delete=models.CASCADE)
    work = models.BigIntegerField(db_default=0)
    evidence = models.BigIntegerField(db_default=0)
    images = models.BigIntegerField(db_default=0)
    findings = models.BigIntegerField(db_default=0)
    people = models.BigIntegerField(db_default=0)
    vehicles = models.BigIntegerField(db_default=0)
    important = models.BigIntegerField(db_default=0)
    search = models.BigIntegerField(db_default=0)

    def __str__(self):
        return f"Activity in case {self.case_id}"

    def live_versions(self):
        # The search revision includes person points of interest. Keep these
        # UI invalidations separate from permanent deletion inventories.
        return self.versions() | {"search": self.search}

    def versions(self):
        return {
            name: getattr(self, name)
            for name in (
                "work",
                "evidence",
                "images",
                "findings",
                "people",
                "vehicles",
                "important",
            )
        }


class CaseMembership(models.Model):
    class Role(models.TextChoices):
        VIEWER = "viewer", "Viewer"
        EDITOR = "editor", "Editor"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="case_memberships",
    )
    role = models.CharField(max_length=6, choices=Role, default=Role.VIEWER)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("case", "user"), name="cases_unique_membership"
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=("viewer", "editor")),
                name="cases_valid_membership_role",
            ),
        ]

    def __str__(self):
        return f"{self.user} ({self.get_role_display()})"

    def clean(self):
        super().clean()
        if (
            self.case_id
            and self.user_id
            and Case.objects.filter(pk=self.case_id, owner_id=self.user_id).exists()
        ):
            raise ValidationError(
                {"user": "The owner already has access to this case."}
            )


class DigestSubscription(models.Model):
    """Only the named recipient can start the offered weekly schedule."""

    class Topics(models.TextChoices):
        BOTH = "both", "New evidence and reviewed findings"
        EVIDENCE = "evidence", "New evidence"
        REVIEWS = "reviews", "Reviewed findings"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey(
        Case, on_delete=models.CASCADE, related_name="digest_subscriptions"
    )
    offered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    membership = models.OneToOneField(
        CaseMembership,
        null=True,
        on_delete=models.CASCADE,
        related_name="digest_subscription",
    )
    weekday = models.PositiveSmallIntegerField(
        choices=list(
            enumerate(
                (
                    "Monday",
                    "Tuesday",
                    "Wednesday",
                    "Thursday",
                    "Friday",
                    "Saturday",
                    "Sunday",
                )
            )
        ),
        verbose_name="Weekly cutoff at 00:00 UTC",
    )
    topics = models.CharField(max_length=8, choices=Topics, default=Topics.BOTH)
    include_briefs = models.BooleanField(
        default=False, verbose_name="Link case briefs issued during the week"
    )
    window_start = models.DateTimeField(null=True)
    delivery = models.ForeignKey(
        "core.TaskDelivery", null=True, on_delete=models.SET_NULL
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["case", "recipient"], name="one_case_digest_subscription"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    weekday__lte=6, topics__in=("both", "evidence", "reviews")
                ),
                name="case_digest_valid_schedule",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(membership__isnull=True, recipient=models.F("offered_by"))
                    | (
                        models.Q(membership__isnull=False)
                        & ~models.Q(recipient=models.F("offered_by"))
                    )
                ),
                name="case_digest_membership_or_owner",
            ),
        ]

    def __str__(self):
        return f"Weekly digest subscription {self.pk}"


class CaseDigest(models.Model):
    """One published window. Keep pointers only, never a second evidence store."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    subscription = models.ForeignKey(
        DigestSubscription, on_delete=models.CASCADE, related_name="digests"
    )
    starts_at = models.DateTimeField()
    cutoff = models.DateTimeField()
    published_at = models.DateTimeField(auto_now_add=True)
    evidence = models.JSONField(default=list)
    reviews = models.JSONField(default=list)
    briefs = models.JSONField(default=list)
    processing_pending = models.BooleanField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subscription", "cutoff"], name="one_digest_per_case_cutoff"
            ),
            models.CheckConstraint(
                condition=models.Q(starts_at__lt=models.F("cutoff")),
                name="case_digest_ordered_window",
            ),
        ]

    def __str__(self):
        return f"Case digest {self.pk}"


class CaseInvitation(models.Model):
    """A revocable, email-bound invitation; raw tokens are never stored."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField(max_length=254)
    role = models.CharField(
        max_length=6, choices=CaseMembership.Role, default=CaseMembership.Role.VIEWER
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="case_invitations_sent",
    )
    token_digest = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="case_invitations_accepted",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    delivery_failed = models.BooleanField(default=False)

    class Meta:
        ordering = ("-created_at", "pk")
        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                models.F("case"),
                condition=models.Q(accepted_at__isnull=True, revoked_at__isnull=True),
                name="cases_one_pending_invitation",
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=("viewer", "editor")),
                name="cases_valid_invitation_role",
            ),
        ]
        indexes = [
            # PostgreSQL iexact uses UPPER, including when verifying an invitee.
            models.Index(
                Upper("email"),
                models.F("case"),
                condition=models.Q(accepted_at__isnull=True, revoked_at__isnull=True),
                name="cases_pending_email_match",
            ),
        ]

    def __str__(self):
        return f"{self.email} ({self.get_role_display()})"

    @classmethod
    def pending_for_email(cls, case, email):
        return cls.objects.filter(
            case=case,
            email__iexact=email,
            accepted_at__isnull=True,
            revoked_at__isnull=True,
        )

    @property
    def status(self):
        if self.accepted_at:
            return "Accepted"
        if self.revoked_at:
            return "Revoked"
        if self.expires_at <= timezone.now():
            return "Expired"
        if self.delivery_failed:
            return "Delivery failed"
        return "Pending"

    @property
    def is_pending(self):
        return not self.accepted_at and not self.revoked_at
