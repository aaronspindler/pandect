"""Join graph handoffs and time comparison in the local preview."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0072_graph_revision"),
        ("core", "0072_time_comparison"),
    ]

    operations = []
