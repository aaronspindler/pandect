from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0052_remove_chat_completed_topics")]

    operations = [
        migrations.RemoveIndex(
            model_name="analysisrun",
            name="analysis_active_case",
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    "ALTER INDEX activity_core_analysisrun_active "
                    "RENAME TO analysis_active_case_status",
                    "ALTER INDEX analysis_active_case_status "
                    "RENAME TO activity_core_analysisrun_active",
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name="analysisrun",
                    index=models.Index(
                        fields=("case", "status"),
                        condition=models.Q(status__in=("queued", "running")),
                        name="analysis_active_case_status",
                    ),
                ),
            ],
        ),
    ]
