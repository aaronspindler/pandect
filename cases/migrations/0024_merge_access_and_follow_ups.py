"""Join the independent access notifications and follow-up tables in this preview."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("cases", "0023_case_access_events"),
        ("cases", "0023_case_follow_ups"),
    ]

    operations = []
