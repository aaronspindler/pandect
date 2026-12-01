import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0045_gatewayrequest_daily_report")]

    operations = [
        migrations.CreateModel(
            name="TaskDelivery",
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
                ("task_path", models.TextField()),
                ("args_kwargs", models.JSONField()),
                ("queue_name", models.CharField(max_length=32)),
                ("priority", models.IntegerField(default=0)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("READY", "Ready"),
                            ("RUNNING", "Running"),
                            ("SUCCESSFUL", "Successful"),
                            ("FAILED", "Failed"),
                        ],
                        default="READY",
                        max_length=10,
                    ),
                ),
                ("enqueued_at", models.DateTimeField(auto_now_add=True)),
                ("run_after", models.DateTimeField(null=True)),
                ("published_at", models.DateTimeField(null=True)),
                ("started_at", models.DateTimeField(null=True)),
                ("finished_at", models.DateTimeField(null=True)),
                ("return_value", models.JSONField(null=True)),
            ],
            options={
                "indexes": [
                    models.Index(
                        condition=models.Q(published_at__isnull=True, status="READY"),
                        fields=["run_after", "-priority", "enqueued_at"],
                        name="core_task_unpublished_idx",
                    ),
                    models.Index(
                        fields=["task_path", "status"], name="core_task_path_status_idx"
                    ),
                ]
            },
        )
    ]
