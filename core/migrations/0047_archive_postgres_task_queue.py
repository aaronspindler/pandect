"""Move pending deliveries to the Celery outbox and fence the old queue."""

from datetime import UTC, datetime

from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError

LEGACY_TABLE = "django_tasks_database_dbtaskresult"
ARCHIVE_TABLE = "pandect_legacy_task_delivery"
IMMEDIATE = datetime(9999, 1, 1, tzinfo=UTC)
QUEUES = ("default", "analysis")
TASK_PATHS = (
    "cases.transfer_tasks.clean_case_transfer",
    "cases.transfer_tasks.run_case_transfer",
    "core.analysis.tasks.prepare_case_analysis",
    "core.analysis.tasks.process_analysis",
    "core.case_search.lifecycle.sync_index",
    "core.evidence_chat.tasks.process_chat_turn",
    "core.tasks.expire_deletion_review",
    "core.tasks.worker_probe",
    "geo.tasks.assess_trip_address_lookup",
    "geo.tasks.expire_trip_address_retry",
    "geo.tasks.prepare_trip_addresses",
    "geo.tasks.process_vehicle_import",
    "geo.tasks.process_vehicle_trips",
    "geo.tasks.retire_trip_snapshots",
    "phone.call_history_jobs.process_call_history",
    "phone.daily_tasks.generate_daily_report",
    "phone.daily_tasks.prepare_daily_reports",
    "phone.message_import_files.expire_review_images",
)


def move_pending_deliveries(apps, schema_editor):
    connection = schema_editor.connection
    legacy = schema_editor.quote_name(LEGACY_TABLE)
    archive = schema_editor.quote_name(ARCHIVE_TABLE)
    delivery = schema_editor.quote_name(
        apps.get_model("core", "TaskDelivery")._meta.db_table
    )
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
        if LEGACY_TABLE not in tables:
            return
        if ARCHIVE_TABLE in tables:
            raise RuntimeError("The legacy task archive already exists.")

        # Refuse concurrent use during cutover. The rename fences subsequent old writes.
        cursor.execute(f"LOCK TABLE {legacy} IN ACCESS EXCLUSIVE MODE NOWAIT")
        cursor.execute(
            f"""
            SELECT id
            FROM {legacy}
            WHERE status = 'READY'
              AND (
                  backend_name <> 'default'
                  OR task_path <> ALL(%s)
                  OR queue_name <> ALL(%s)
                  OR jsonb_typeof(args_kwargs->'args') IS DISTINCT FROM 'array'
                  OR jsonb_typeof(args_kwargs->'kwargs') IS DISTINCT FROM 'object'
              )
            LIMIT 1
            """,
            [list(TASK_PATHS), list(QUEUES)],
        )
        if unsupported := cursor.fetchone():
            raise RuntimeError(
                f"Legacy delivery {unsupported[0]} is unsupported. "
                "Review it with the previous release before migrating."
            )

        cursor.execute(
            f"""
            INSERT INTO {delivery}
                (id, task_path, args_kwargs, queue_name, priority, enqueued_at,
                 run_after, status)
            SELECT id, task_path, args_kwargs, queue_name, priority, enqueued_at,
                   NULLIF(run_after, %s), status
            FROM {legacy}
            WHERE status = 'READY'
            """,
            [IMMEDIATE],
        )
        cursor.execute(f"ALTER TABLE {legacy} RENAME TO {archive}")


def protect_populated_cutover(apps, schema_editor):
    if ARCHIVE_TABLE in schema_editor.connection.introspection.table_names():
        raise IrreversibleError(
            "Restore the matching pre-cutover database and evidence backup "
            "to return to the PostgreSQL task queue."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0046_taskdelivery"),
        ("socialmedia", "0006_remove_instagram_pilot"),
    ]

    operations = [
        migrations.RunPython(move_pending_deliveries, protect_populated_cutover),
    ]
