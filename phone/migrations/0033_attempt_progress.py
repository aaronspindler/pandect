from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("phone", "0032_instagram_review_activity")]

    operations = [
        migrations.AddField(
            model_name="callhistoryimport",
            name="progress_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
