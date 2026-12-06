import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0063_hosted_upload_attempt")]

    operations = [
        migrations.CreateModel(
            name="HostedSearchRecheck",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "index",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="recheck",
                        to="core.hostedsearchindex",
                    ),
                ),
                ("page", models.PositiveIntegerField(default=0, null=True)),
                ("pending_delete_id", models.CharField(blank=True, max_length=128)),
                ("repair_item", models.UUIDField(null=True)),
                ("rechecked_at", models.DateTimeField(null=True)),
            ],
        ),
    ]
