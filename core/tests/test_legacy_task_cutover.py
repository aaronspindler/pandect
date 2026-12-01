import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from django.db import OperationalError, connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase

BEFORE = [("core", "0046_taskdelivery")]
AFTER = [("core", "0047_archive_postgres_task_queue")]
LEGACY_TABLE = "django_tasks_database_dbtaskresult"
ARCHIVE_TABLE = "pandect_legacy_task_delivery"
IMMEDIATE = datetime(9999, 1, 1, tzinfo=UTC)
ENQUEUED = datetime(2026, 11, 30, 9, 30, tzinfo=UTC)


class LegacyTaskCutoverTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        self.latest = executor.loader.graph.leaf_nodes()
        self.assertFalse(
            {LEGACY_TABLE, ARCHIVE_TABLE} & set(connection.introspection.table_names())
        )
        self.addCleanup(self.restore_schema)
        executor.migrate(BEFORE)
        self.delivery = executor.loader.project_state(BEFORE).apps.get_model(
            "core", "TaskDelivery"
        )
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                CREATE TABLE {LEGACY_TABLE} (
                    id uuid PRIMARY KEY,
                    status text NOT NULL,
                    enqueued_at timestamptz NOT NULL,
                    args_kwargs jsonb NOT NULL,
                    priority integer NOT NULL,
                    task_path text NOT NULL,
                    queue_name text NOT NULL,
                    backend_name text NOT NULL,
                    run_after timestamptz NOT NULL
                )
                """
            )

    def restore_schema(self):
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS {LEGACY_TABLE}, {ARCHIVE_TABLE}")
        MigrationExecutor(connection).migrate(self.latest)

    def retain_delivery(
        self,
        *,
        status="READY",
        queue="default",
        task_path="core.tasks.worker_probe",
        run_after=IMMEDIATE,
    ):
        job_id = uuid4()
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO {LEGACY_TABLE}
                    (id, status, enqueued_at, args_kwargs, priority,
                     task_path, queue_name, backend_name, run_after)
                VALUES (%s, %s, %s, %s::jsonb, 4, %s, %s, 'default', %s)
                """,
                [
                    job_id,
                    status,
                    ENQUEUED,
                    json.dumps({"args": ["synthetic-argument"], "kwargs": {}}),
                    task_path,
                    queue,
                    run_after,
                ],
            )
        return job_id

    def test_copies_ready_deliveries_and_archives_the_original_table(self):
        recorder = MigrationRecorder(connection)
        vendor_leaf = (
            "django_tasks_database",
            "0021_conditional_partial_index_ordering",
        )
        recorder.record_applied(*vendor_leaf)
        self.addCleanup(recorder.record_unapplied, *vendor_leaf)
        delayed = ENQUEUED + timedelta(days=2)
        immediate_job = self.retain_delivery()
        delayed_job = self.retain_delivery(queue="analysis", run_after=delayed)
        running = self.retain_delivery(status="RUNNING")
        finished = self.retain_delivery(status="SUCCESSFUL")
        failed = self.retain_delivery(status="FAILED")

        executor = MigrationExecutor(connection)
        executor.loader.check_consistent_history(connection)
        executor.migrate(AFTER)

        tables = connection.introspection.table_names()
        self.assertNotIn(LEGACY_TABLE, tables)
        self.assertIn(ARCHIVE_TABLE, tables)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT id, status FROM {ARCHIVE_TABLE}")
            self.assertEqual(
                dict(cursor.fetchall()),
                {
                    immediate_job: "READY",
                    delayed_job: "READY",
                    running: "RUNNING",
                    finished: "SUCCESSFUL",
                    failed: "FAILED",
                },
            )
        self.assertCountEqual(
            self.delivery.objects.values_list("pk", "queue_name", "run_after"),
            [(immediate_job, "default", None), (delayed_job, "analysis", delayed)],
        )
        for delivery in self.delivery.objects.all():
            self.assertEqual(delivery.status, "READY")
            self.assertEqual(delivery.enqueued_at, ENQUEUED)
            self.assertEqual(delivery.priority, 4)
            self.assertEqual(delivery.task_path, "core.tasks.worker_probe")
            self.assertEqual(
                delivery.args_kwargs, {"args": ["synthetic-argument"], "kwargs": {}}
            )
            self.assertIsNone(delivery.published_at)

        MigrationExecutor(connection).migrate(AFTER)
        self.assertEqual(self.delivery.objects.count(), 2)
        with self.assertRaisesMessage(IrreversibleError, "matching pre-cutover"):
            MigrationExecutor(connection).migrate(BEFORE)

    def test_unknown_pending_deliveries_abort_without_copying_or_renaming(self):
        self.retain_delivery()
        unsupported = self.retain_delivery(task_path="retired.tasks.unknown_task")
        with self.assertRaisesMessage(RuntimeError, f"Legacy delivery {unsupported}"):
            MigrationExecutor(connection).migrate(AFTER)

        self.assertIn(LEGACY_TABLE, connection.introspection.table_names())
        self.assertNotIn(ARCHIVE_TABLE, connection.introspection.table_names())
        self.assertFalse(self.delivery.objects.exists())

    def test_cutover_refuses_a_concurrent_legacy_writer(self):
        self.retain_delivery()
        writer = connection.copy()
        try:
            writer.set_autocommit(False)
            with writer.cursor() as cursor:
                cursor.execute(f"LOCK TABLE {LEGACY_TABLE} IN ROW EXCLUSIVE MODE")

            with self.assertRaisesMessage(OperationalError, "could not obtain lock"):
                MigrationExecutor(connection).migrate(AFTER)
        finally:
            writer.close()

        self.assertIn(LEGACY_TABLE, connection.introspection.table_names())
        self.assertNotIn(ARCHIVE_TABLE, connection.introspection.table_names())
        self.assertFalse(self.delivery.objects.exists())
