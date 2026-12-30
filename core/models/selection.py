"""Ordered working sets and reviewed graph selections within a case."""

import json
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class SavedSelection(models.Model):
    MAX_MEMBERS = 500
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    name = models.CharField(max_length=160)
    working_set = models.BooleanField(default=False, db_default=False)
    members = models.JSONField(default=list, blank=True)
    revision = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_selections",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_selections",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name", "pk")
        constraints = [
            models.UniqueConstraint(
                models.functions.Lower("name"),
                "case",
                condition=models.Q(working_set=True),
                name="working_set_case_name",
            ),
            models.CheckConstraint(
                condition=models.Q(name__regex=r"\S"), name="selection_name_present"
            ),
            models.CheckConstraint(
                condition=models.Q(revision__gte=1), name="selection_revision_positive"
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if not isinstance(self.members, list) or len(self.members) > self.MAX_MEMBERS:
            raise ValidationError("A selection supports at most 500 items.")
        if len(json.dumps(self.members).encode()) > 262144:
            raise ValidationError(
                "The selection references exceed the supported limit."
            )
        if (
            not self._state.adding
            and type(self)
            .objects.filter(pk=self.pk)
            .exclude(case_id=self.case_id)
            .exists()
        ):
            raise ValidationError("Selections cannot move between cases.")


class GraphRevision(models.Model):
    """Case-local record of the finding versions and decisions reviewed together."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey(
        "cases.Case", on_delete=models.CASCADE, related_name="graph_revisions"
    )
    selection = models.UUIDField(default=uuid4, editable=False)
    number = models.PositiveIntegerField()
    saved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_only = models.BooleanField()
    references = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["case", "selection", "number"], name="graph_revision_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(number__gte=1), name="graph_revision_positive"
            ),
        ]

    def __str__(self):
        return f"Graph {self.selection} · Version {self.number}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Save a new graph version instead.")
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)
