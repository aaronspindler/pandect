from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0064_hosted_search_recheck")]

    operations = [
        migrations.AddField(
            model_name="hostedsearchitem",
            name="key_signature",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=43
            ),
        ),
        migrations.AddField(
            model_name="hostedsearchrecheck",
            name="pending_delete_key",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=128
            ),
        ),
    ]
