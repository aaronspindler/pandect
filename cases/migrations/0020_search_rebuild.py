from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("cases", "0019_case_external_services")]

    operations = [
        migrations.AddField(
            model_name="case",
            name="search_index_deleted",
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
    ]
