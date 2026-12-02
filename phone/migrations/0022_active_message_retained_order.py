from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("phone", "0021_communicationcontext_native_uuid_index")]

    operations = [
        migrations.AddIndex(
            model_name="textmessageevidence",
            index=models.Index(
                fields=("case", "created_at", "id"),
                condition=models.Q(is_archived=False),
                name="phone_active_message_retained",
            ),
        )
    ]
