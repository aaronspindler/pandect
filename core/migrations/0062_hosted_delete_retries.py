from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0061_hosted_pending_delete")]

    operations = [
        migrations.AddField(
            model_name="hostedsearchitem",
            name="delete_failures",
            field=models.PositiveSmallIntegerField(default=0, db_default=0),
        ),
        migrations.AddField(
            model_name="hostedsearchitem",
            name="delete_retry_at",
            field=models.DateTimeField(null=True),
        ),
    ]
