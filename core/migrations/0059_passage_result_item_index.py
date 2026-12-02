import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0058_finding_catalogue_visibility")]

    operations = [
        migrations.AddIndex(
            model_name="extractedpassage",
            index=models.Index(
                fields=["result", "item_index"], name="passage_result_item"
            ),
        ),
        migrations.AlterField(
            model_name="extractedpassage",
            name="result",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="passages",
                to="core.analysisresult",
            ),
        ),
    ]
