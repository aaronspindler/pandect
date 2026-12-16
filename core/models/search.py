"""Private Cloudflare destinations, delivery cursors and canonical passage receipts."""

from uuid import uuid4

from django.db import models


class HostedSearchIndex(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    # A deletion receipt has to outlive the case. It contains no source data.
    case_key = models.UUIDField(db_index=True)
    revision = models.UUIDField()
    account = models.CharField(max_length=32)
    namespace = models.CharField(max_length=64)
    r2_bucket = models.CharField(max_length=63, blank=True, db_default="")
    # Keep old source checkpoints and keyword settings for a reversible upgrade.
    r2_sync = models.JSONField(default=dict, blank=True, db_default={})
    progressed_at = models.DateTimeField(null=True, editable=False)
    keyword_match_mode = models.CharField(
        max_length=3, default="and", db_default="or", editable=False
    )
    provisioned = models.BooleanField(default=False)
    retired = models.BooleanField(default=False)
    # Older retired rows may only reflect an off switch. Never infer a delete.
    cleanup_requested = models.BooleanField(default=False, db_default=False)
    phase = models.PositiveSmallIntegerField(default=0)
    cursor = models.UUIDField(null=True)
    status = models.CharField(max_length=12, default="queued")
    token = models.UUIDField(default=uuid4)
    failures = models.PositiveSmallIntegerField(default=0)
    error_code = models.CharField(max_length=40, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["case_key"],
                condition=models.Q(retired=False),
                name="hosted_one_live_index",
            )
        ]

    def __str__(self):
        return f"Private case index {self.id}"

    @property
    def instance(self):
        return "pc-" + self.id.hex


class HostedSearchRecheck(models.Model):
    """Checkpoint for a requested comparison of the complete private inventory."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    index = models.OneToOneField(
        HostedSearchIndex,
        on_delete=models.CASCADE,
        related_name="recheck",
    )
    # Zero requests a fresh local inventory. Positive pages scan the provider.
    page = models.PositiveIntegerField(null=True, default=0)
    pending_delete_id = models.CharField(max_length=128, blank=True)
    pending_delete_key = models.CharField(
        max_length=128, blank=True, default="", db_default=""
    )
    repair_item = models.UUIDField(null=True)
    r2_cursor = models.TextField(blank=True, db_default="")
    rechecked_at = models.DateTimeField(null=True)

    def __str__(self):
        return f"Private index recheck {self.index_id}"


class HostedSearchSource(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    index = models.ForeignKey(HostedSearchIndex, on_delete=models.CASCADE)
    surface = models.CharField(max_length=16)
    kind = models.CharField(max_length=24, blank=True)
    source_key = models.UUIDField()
    group_leader = models.ForeignKey(
        "self", null=True, on_delete=models.SET_NULL, related_name="group_members"
    )
    dirty = models.BooleanField(default=True)
    offset = models.PositiveIntegerField(default=0)
    # A missing source outlives the removal of its last indexed receipt.
    unavailable_since_indexing = models.BooleanField(default=False, db_default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["index", "surface", "kind", "source_key"],
                name="hosted_source_identity",
            ),
        ]
        indexes = [
            models.Index(
                fields=["index", "id"],
                condition=models.Q(dirty=True),
                name="hosted_dirty_sources",
            ),
        ]

    def __str__(self):
        return f"{self.surface} {self.source_key}"


class HostedSearchRefresh(models.Model):
    """Resume the reconciliation of an archived or restored original."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    index = models.ForeignKey(HostedSearchIndex, on_delete=models.CASCADE)
    kind = models.CharField(max_length=24)
    source_key = models.UUIDField()
    phase = models.PositiveSmallIntegerField(default=0)
    cursor = models.UUIDField(null=True)
    analysis_prepared = models.BooleanField(default=False, db_default=False)
    superseded = models.BooleanField(default=False, db_default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["index", "kind", "source_key"],
                condition=models.Q(superseded=False),
                name="hosted_refresh_identity",
            ),
        ]

    def __str__(self):
        return f"Search refresh {self.id}"


class HostedSearchRefreshResult(models.Model):
    """An affected analysis result materialized for one reconciliation."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    refresh = models.ForeignKey(
        HostedSearchRefresh, on_delete=models.CASCADE, related_name="analysis_results"
    )
    result = models.ForeignKey("core.AnalysisResult", on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("refresh", "result"), name="hosted_refresh_result_once"
            )
        ]

    def __str__(self):
        return f"Search refresh result {self.pk}"


class HostedSearchItem(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    source = models.ForeignKey(HostedSearchSource, on_delete=models.CASCADE)
    version = models.CharField(max_length=64)
    start = models.PositiveIntegerField()
    length = models.PositiveSmallIntegerField()
    digest = models.CharField(max_length=64)
    available_at = models.DateTimeField()
    event_start = models.DateTimeField()
    event_end = models.DateTimeField()
    remote_id = models.CharField(max_length=128, blank=True)
    key_signature = models.CharField(
        max_length=43, blank=True, default="", db_default=""
    )
    status = models.CharField(max_length=10, default="queued")
    attempt_started_at = models.DateTimeField(null=True)
    checked_at = models.DateTimeField(null=True)
    upload_failures = models.PositiveSmallIntegerField(default=0, db_default=0)
    upload_retry_at = models.DateTimeField(null=True)
    delete_failures = models.PositiveSmallIntegerField(default=0, db_default=0)
    delete_retry_at = models.DateTimeField(null=True)
    r2_removed = models.BooleanField(default=False, db_default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "version", "start", "event_start", "event_end"],
                name="hosted_item_window",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "checked_at"]),
            models.Index(
                fields=["id"],
                condition=models.Q(status="delete"),
                name="hosted_pending_delete",
            ),
        ]

    def __str__(self):
        return f"Search passage {self.id}"

    @property
    def filename(self):
        key = self.id.hex
        if self.key_signature:
            key += f"-{self.key_signature}"
        return key + ".txt"
