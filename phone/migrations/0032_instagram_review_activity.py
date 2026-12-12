from importlib import import_module

from django.db import migrations

change_triggers = import_module("cases.migrations.0004_case_activity").change_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("phone", "0031_conversation_deletion_target_default"),
        ("cases", "0004_case_activity"),
    ]
    operations = list(
        change_triggers("instagram_review", ("phone_instagramreview",), ("work",))
    )
