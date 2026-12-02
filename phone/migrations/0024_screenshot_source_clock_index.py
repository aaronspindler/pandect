from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("phone", "0023_message_attachment_media")]

    operations = [
        migrations.AddIndex(
            model_name="screenshotmessagecontext",
            index=models.Index(
                fields=("time_source_kind", "time_source_id", "case"),
                condition=models.Q(time_source_id__isnull=False),
                name="phone_screenshot_source_clock",
            ),
        ),
        migrations.RemoveIndex(
            model_name="screenshotmessagecontext",
            name="phone_screenshot_clock_source",
        ),
    ]
