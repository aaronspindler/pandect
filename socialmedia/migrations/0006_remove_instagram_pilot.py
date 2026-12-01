"""Remove the unused Instagram collector, including its isolated deliveries."""

from importlib import import_module

from django.db import migrations

PILOT_MODELS = (
    "InstagramComparison",
    "InstagramCapture",
    "InstagramCheck",
    "InstagramMonitor",
    "InstagramConnection",
    "InstagramTargetApproval",
)


def remove_pilot_records(apps, schema_editor):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        if "django_tasks_database_dbtaskresult" in connection.introspection.table_names(
            cursor
        ):
            cursor.execute(
                "DELETE FROM django_tasks_database_dbtaskresult "
                "WHERE queue_name = %s AND task_path = %s",
                ["instagram", "socialmedia.tasks.check_instagram_monitor"],
            )
    permissions = apps.get_model("auth", "Permission")
    permissions.objects.using(connection.alias).filter(
        content_type__app_label="socialmedia",
        content_type__model__in=[name.lower() for name in PILOT_MODELS],
    ).delete()


def remove_activity_hooks():
    activity = import_module("cases.migrations.0004_case_activity")
    monitor_triggers = list(
        activity.change_triggers("work", ("socialmedia_instagrammonitor",), ("work",))
    )[1:]  # The work function is also used by active processing tables.
    check_triggers = activity.change_triggers(
        "monitors",
        ("socialmedia_instagramcheck",),
        ("work",),
        "changed JOIN socialmedia_instagrammonitor m ON monitor_id = m.id",
    )
    check_index = activity.active_index(
        "socialmedia_instagramcheck", "monitor_id", "status = 'running'"
    )
    return [
        migrations.RunSQL(operation.reverse_sql, operation.sql)
        for operation in reversed([*monitor_triggers, *check_triggers, check_index])
    ]


class Migration(migrations.Migration):
    dependencies = [
        ("cases", "0004_case_activity"),
        ("socialmedia", "0005_instagram_target_approval"),
    ]

    operations = [
        migrations.RunPython(remove_pilot_records, migrations.RunPython.noop),
        *remove_activity_hooks(),
        *(migrations.DeleteModel(name=name) for name in PILOT_MODELS),
    ]
