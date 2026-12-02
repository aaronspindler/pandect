from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0053_consolidate_analysis_active_case_index")]

    operations = [
        migrations.AddIndex(
            model_name="analysisrun",
            index=models.Index(
                fields=["case", "equivalence_key", "-created_at", "-id"],
                name="analysis_case_equiv_latest",
            ),
        ),
        migrations.AlterField(
            model_name="analysisrun",
            name="equivalence_key",
            field=models.CharField(default="", editable=False, max_length=64),
        ),
    ]
