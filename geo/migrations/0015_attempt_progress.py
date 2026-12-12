from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("geo", "0014_vehicle_retained_order")]

    operations = [
        migrations.AddField(
            model_name="vehiclelocationimport",
            name="progress_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="vehicletripgeneration",
            name="progress_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
