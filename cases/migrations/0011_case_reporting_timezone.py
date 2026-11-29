from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("cases", "0010_external_ai")]

    operations = [
        migrations.AddField(
            model_name="case",
            name="reporting_timezone",
            field=models.CharField(
                blank=True, default="", editable=False, max_length=100
            ),
        ),
    ]
