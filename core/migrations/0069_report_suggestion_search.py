"""Make existing report-only AI suggestions searchable without changing reports."""

from django.db import migrations

from core.analysis.report_suggestions_v1 import backfill_reports


def backfill(apps, schema_editor):
    backfill_reports(apps, using=schema_editor.connection.alias)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("core", "0068_exact_search_trigrams")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
