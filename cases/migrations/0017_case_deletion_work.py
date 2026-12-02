from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("cases", "0016_case_transfer_package_sha256")]

    operations = [
        migrations.AddField(
            model_name="case",
            name="deletion_requested_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="case",
            name="deletion_error",
            field=models.CharField(
                blank=True, db_default="", default="", editable=False, max_length=16
            ),
        ),
    ]
