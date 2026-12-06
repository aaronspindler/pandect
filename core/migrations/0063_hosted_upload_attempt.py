from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0062_hosted_delete_retries")]

    operations = [
        migrations.AddField(
            model_name="hostedsearchitem",
            name="attempt_started_at",
            field=models.DateTimeField(null=True),
        ),
    ]
