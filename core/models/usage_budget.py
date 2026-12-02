"""Shared counters for bounded work across web and worker processes."""

from uuid import uuid4

from django.db import models


class UsageBudget(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    scope = models.CharField(max_length=64)
    subject = models.CharField(max_length=64)
    window_started_at = models.DateTimeField()
    used = models.PositiveBigIntegerField()

    class Meta:
        indexes = [
            models.Index(
                fields=("scope", "window_started_at"), name="usage_budget_window"
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("scope", "subject"), name="unique_usage_budget_subject"
            )
        ]

    def __str__(self):
        return f"Usage budget {self.scope}"
