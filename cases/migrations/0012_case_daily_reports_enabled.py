from django.db import migrations, models


def preserve_reporting_consent(apps, schema_editor):
    cases = apps.get_model("cases", "Case").objects.using(
        schema_editor.connection.alias
    )
    cases.exclude(reporting_timezone="").update(daily_reports_enabled=True)


class Migration(migrations.Migration):
    dependencies = [("cases", "0011_case_reporting_timezone")]
    operations = [
        migrations.AddField(
            model_name="case",
            name="daily_reports_enabled",
            field=models.BooleanField(default=False, db_default=False, editable=False),
        ),
        migrations.RunPython(preserve_reporting_consent, migrations.RunPython.noop),
    ]
