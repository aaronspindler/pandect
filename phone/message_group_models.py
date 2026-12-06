"""Investigator-confirmed matches between independently retained messages."""

from uuid import uuid4

from django.conf import settings
from django.db import models
from django.utils import timezone


class ConversationMessageGroup(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    sender = models.ForeignKey(
        "people.Person", on_delete=models.RESTRICT, related_name="+"
    )
    recipient = models.ForeignKey(
        "people.Person", on_delete=models.RESTRICT, related_name="+"
    )
    anchor = models.ForeignKey(
        "phone.TextMessageEvidence",
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=("case", "sender", "recipient"))]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(sender=models.F("recipient")),
                name="phone_message_group_direct_pair",
            ),
        ]

    def __str__(self):
        return f"Conversation match group {self.pk}"


class ConversationMessageMembership(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    group = models.ForeignKey(
        ConversationMessageGroup, on_delete=models.CASCADE, related_name="memberships"
    )
    message = models.ForeignKey(
        "phone.TextMessageEvidence",
        on_delete=models.CASCADE,
        related_name="conversation_memberships",
    )
    is_anchor_copy = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    matched_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    matched_at = models.DateTimeField(default=timezone.now)
    removed_at = models.DateTimeField(null=True)
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("message",),
                condition=models.Q(removed_at__isnull=True),
                name="phone_message_one_active_match",
            ),
            models.CheckConstraint(
                condition=models.Q(removed_at__isnull=False)
                | models.Q(removed_by__isnull=True),
                name="phone_message_match_removal",
            ),
        ]

    def __str__(self):
        return f"Conversation match membership {self.pk}"
