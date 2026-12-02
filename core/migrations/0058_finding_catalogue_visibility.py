from django.db import migrations, models

from core.analysis.catalogue_policy_v1 import materialize_catalogue_visibility


def classify_findings(apps, schema_editor):
    findings = apps.get_model("core", "AnalysisFinding")
    materialize_catalogue_visibility(
        findings.objects.using(schema_editor.connection.alias)
    )


class Migration(migrations.Migration):
    dependencies = [("core", "0057_analysis_batch_source_checkpoint")]

    operations = [
        migrations.AddField(
            model_name="analysisfinding",
            name="catalogue_visibility",
            field=models.CharField(
                choices=[
                    ("finding", "Finding"),
                    ("run_detail", "Run detail"),
                    ("report_detail", "Report detail"),
                ],
                db_default="finding",
                default="finding",
                editable=False,
                max_length=16,
            ),
        ),
        migrations.RunPython(classify_findings, reverse_code=migrations.RunPython.noop),
    ]
