from uuid import uuid4

from django.db import models
from django.db.models import Q
from django.db.models.functions import Now


class TaskStatus(models.TextChoices):
    READY = "READY"
    RUNNING = "RUNNING"
    SUCCESSFUL = "SUCCESSFUL"
    FAILED = "FAILED"


class TaskDeliveryQuerySet(models.QuerySet):
    def ready(self):
        return self.filter(status=TaskStatus.READY).filter(
            Q(run_after__isnull=True) | Q(run_after__lte=Now())
        )


class TaskDelivery(models.Model):
    """Transactional Celery dispatch and private delivery metadata."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    task_path = models.TextField()
    args_kwargs = models.JSONField()
    queue_name = models.CharField(max_length=32)
    priority = models.IntegerField(default=0)
    status = models.CharField(
        max_length=10, choices=TaskStatus, default=TaskStatus.READY
    )
    enqueued_at = models.DateTimeField(auto_now_add=True)
    run_after = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    return_value = models.JSONField(null=True)

    objects = TaskDeliveryQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(
                fields=["run_after", "-priority", "enqueued_at"],
                condition=Q(status=TaskStatus.READY, published_at__isnull=True),
                name="core_task_unpublished_idx",
            ),
            models.Index(
                fields=["task_path", "status"], name="core_task_path_status_idx"
            ),
        ]

    def __str__(self):
        return str(self.pk)
