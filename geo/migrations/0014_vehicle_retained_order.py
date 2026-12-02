from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("geo", "0013_remove_stage_fingerprint_index")]

    operations = [
        migrations.AddIndex(
            model_name="vehiclelocationevidence",
            index=models.Index(
                fields=("case", "-created_at", "id"),
                condition=models.Q(is_archived=False),
                name="geo_vehicle_retained_order",
            ),
        ),
    ]
