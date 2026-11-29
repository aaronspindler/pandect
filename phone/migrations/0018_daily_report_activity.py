from importlib import import_module

from django.db import migrations

change_triggers = import_module("cases.migrations.0004_case_activity").change_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("phone", "0017_communicationcontext_native_id_unique"),
    ]
    operations = list(
        change_triggers("daily_report", ("phone_dailyconversationreport",), ("work",))
    )
