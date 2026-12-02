from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0054_analysis_case_equivalence_index")]

    operations = [
        migrations.AddIndex(
            model_name="chatsource",
            index=models.Index(
                fields=("turn", "id"),
                condition=models.Q(status__in=("pending", "pending_hit")),
                name="chat_source_pending_order",
            ),
        ),
    ]
