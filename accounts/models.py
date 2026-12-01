from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    """Pandect's user model, configured before the first database migration."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    timezone = models.CharField(max_length=100, blank=True, default="")
    is_historical_actor = models.BooleanField(
        default=False, db_default=False, editable=False
    )

    class Meta(AbstractUser.Meta):
        constraints = [
            models.CheckConstraint(
                condition=models.Q(is_historical_actor=False)
                | models.Q(
                    is_active=False,
                    is_staff=False,
                    is_superuser=False,
                    email="",
                    password__startswith="!",
                ),
                name="accounts_historical_actor_inert",
            ),
        ]

    def history_display_name(self, case):
        if not self.is_historical_actor:
            return self.get_username()
        history = getattr(self, "historical_attribution", None)
        if history is None or history.case_id != case.pk:
            return "Imported investigator"
        return f"{history.label} (imported)"


class HistoricalActor(models.Model):
    """An author identity carried with one case, independent of its access list."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey(
        "cases.Case", on_delete=models.CASCADE, related_name="history_actors"
    )
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="historical_attribution",
    )
    source_key = models.UUIDField()
    label = models.CharField(max_length=150)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("case", "source_key"), name="accounts_case_history_source_key"
            ),
        ]

    def __str__(self):
        return f"Imported investigator {self.pk}"
