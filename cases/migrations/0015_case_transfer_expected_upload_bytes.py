from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("cases", "0014_case_transfer_deletion")]

    operations = [
        migrations.AddField(
            model_name="casetransfer",
            name="expected_upload_bytes",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
    ]
