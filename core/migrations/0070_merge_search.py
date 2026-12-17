"""Join direct search delivery and retained source availability."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0067_hosted_search_source_availability"),
        ("core", "0069_report_suggestion_search"),
    ]

    operations = []
