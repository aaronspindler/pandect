from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("cases", "0015_case_transfer_expected_upload_bytes")]

    operations = [
        migrations.AddField(
            model_name="casetransfer",
            name="package_sha256",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
    ]
