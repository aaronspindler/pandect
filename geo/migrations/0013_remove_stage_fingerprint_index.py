from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("geo", "0012_mitrail_gps_links")]

    operations = [
        migrations.RemoveIndex(
            model_name="vehiclelocationimportrow",
            name="geo_vehicle_batch_i_ee3c6c_idx",
        ),
    ]
