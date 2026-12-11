"""Temporary, private admin reviews for deleting a conversation."""

from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import models
from django.utils import timezone

from core.models.task_delivery import TaskStatus


class ConversationDeletion(models.Model):
    class Status(models.TextChoices):
        PREPARING = "preparing", "Preparing inventory"
        REVIEW = "review", "Ready for review"
        DELETING = "deleting", "Deleting conversation"
        DONE = "done", "Deleted"
        FAILED = "failed", "Stopped"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    anchor_id = models.UUIDField()
    # The legacy targets use a person pair or one source document. Instagram
    # targets use a retained thread that can span several independent originals.
    first_id = models.UUIDField()
    second_id = models.UUIDField(null=True)
    target_kind = models.CharField(max_length=16, blank=True, default="", db_default="")
    label = models.TextField()
    status = models.CharField(max_length=10, choices=Status, default=Status.PREPARING)
    delivery = models.ForeignKey(
        "core.TaskDelivery", null=True, on_delete=models.SET_NULL
    )
    expires_at = models.DateTimeField(db_index=True)
    message_count = models.PositiveIntegerField(default=0)
    fingerprint = models.CharField(max_length=64, blank=True)
    counts = models.JSONField(default=dict)
    record_counts = models.JSONField(default=list)
    entries = models.JSONField(default=list)
    notice = models.CharField(max_length=256, blank=True)

    def __str__(self):
        return f"Conversation deletion {self.pk}"

    @property
    def interrupted(self):
        if self.status not in (self.Status.PREPARING, self.Status.DELETING):
            return False
        return (
            self.delivery is None
            or self.delivery.status == TaskStatus.FAILED
            or self.delivery.enqueued_at < timezone.now() - timedelta(hours=1)
        )
