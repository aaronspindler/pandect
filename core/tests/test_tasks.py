import logging
import subprocess
import sys
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import UUID

from celery.exceptions import Ignore
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection, transaction
from django.db.models.functions import Now
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from kombu.exceptions import OperationalError as BrokerOperationalError

from accounts.tests.testing import verify_test_email
from cases.models import Case
from config.celery import app as celery_app
from core.analysis.services import start_run
from core.analysis.tasks import process_analysis
from core.models import AnalysisRun
from core.task_delivery import (
    TaskDelivery,
    TaskExecutionError,
    TaskStatus,
    execute_delivery,
    task,
)
from core.tasks import worker_probe
from geo.models import LocationEvidence
from text.models import TextEvidence

COMMAND = "core.management.commands.check_task_worker"


def failing_probe(nonce):
    raise ValueError("Synthetic task failure")


def finish_probe(_):
    execute_delivery(TaskDelivery.objects.get().pk)


class QueueTests(TransactionTestCase):
    @override_settings(DEBUG=True)
    def test_worker_executes_a_durable_delivery_once(self):
        delivery = worker_probe.enqueue("synthetic-nonce")
        self.assertEqual(delivery.status, TaskStatus.READY)
        self.assertEqual(delivery.task_path, "core.tasks.worker_probe")
        self.assertIsInstance(delivery.pk, UUID)
        self.assertEqual(delivery.pk.version, 4)
        self.assertIsNone(delivery.started_at)
        self.assertEqual(
            delivery.args_kwargs, {"args": ["synthetic-nonce"], "kwargs": {}}
        )

        celery_app.tasks[delivery.task_path].run(str(delivery.pk))
        self.assertFalse(execute_delivery(delivery.pk))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, TaskStatus.SUCCESSFUL)
        self.assertEqual(delivery.return_value, "synthetic-nonce")

    def test_legacy_broker_name_still_executes_a_durable_delivery(self):
        delivery = worker_probe.enqueue("legacy-nonce")
        celery_app.tasks["pandect.execute"].run(str(delivery.pk))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, TaskStatus.SUCCESSFUL)
        self.assertEqual(delivery.return_value, "legacy-nonce")

    @override_settings(PANDECT_GEOCODER_LOCAL=True)
    def test_dispatch_names_operations_and_routes_analysis(self):
        owner = get_user_model().objects.create_user(username="queue-routing")
        verify_test_email(owner)
        case = Case.objects.create(owner=owner)
        location = LocationEvidence.objects.create(
            case=case,
            uploaded_by=owner,
            title="Synthetic location",
            address="1 Example Road",
        )
        note = TextEvidence.objects.create(
            case=case, uploaded_by=owner, title="Synthetic note", body="Example text"
        )
        with patch.object(celery_app, "send_task") as send:
            networked, _ = start_run(
                owner,
                case.pk,
                "geocode_locations",
                [{"kind": "location", "id": str(location.pk)}],
            )
            deterministic, _ = start_run(
                owner, case.pk, "entities", [{"kind": "text", "id": str(note.pk)}]
            )
            probe = worker_probe.enqueue("synthetic-nonce")

        actual = {call.kwargs["task_id"]: call for call in send.call_args_list}
        for run, queue in ((networked, "analysis"), (deterministic, "default")):
            delivery = TaskDelivery.objects.get(
                args_kwargs={"args": [str(run.pk)], "kwargs": {}}
            )
            key = str(delivery.pk)
            self.assertEqual(
                actual[key].args, ("core.analysis.tasks.process_analysis",)
            )
            self.assertEqual(actual[key].kwargs["args"], (key,))
            self.assertEqual(actual[key].kwargs["queue"], queue)
            self.assertIsNotNone(delivery.published_at)
        key = str(probe.pk)
        self.assertEqual(actual[key].args, ("core.tasks.worker_probe",))
        self.assertEqual(actual[key].kwargs["args"], (key,))
        self.assertEqual(actual[key].kwargs["queue"], "default")

    def test_resend_uses_generic_handler_for_a_retired_path(self):
        delivery = worker_probe.enqueue("retired-nonce")
        TaskDelivery.objects.filter(pk=delivery.pk).update(
            task_path="core.tasks.retired_probe"
        )
        with patch.object(celery_app, "send_task") as send:
            call_command(
                "resend_task_deliveries",
                "--delivery-id",
                str(delivery.pk),
                stdout=StringIO(),
            )
        self.assertEqual(send.call_args.args[0], "pandect.execute")
        with (
            self.assertLogs("core.task_delivery", "WARNING"),
            self.assertRaisesMessage(TaskExecutionError, "Background task failed."),
        ):
            celery_app.tasks["pandect.execute"].run(str(delivery.pk))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, TaskStatus.FAILED)

    def test_broker_failure_leaves_delivery_ready_for_resend(self):
        with (
            patch.object(
                celery_app,
                "send_task",
                side_effect=BrokerOperationalError("synthetic-private-detail"),
            ) as send,
            self.assertLogs("core", "WARNING") as captured,
        ):
            with transaction.atomic():
                delivery = worker_probe.enqueue("synthetic-nonce")
                send.assert_not_called()
            delivery.refresh_from_db()
            self.assertEqual(delivery.status, TaskStatus.READY)
            self.assertIsNone(delivery.published_at)
            self.assertNotIn("synthetic-private-detail", " ".join(captured.output))
            self.assertNotIn("synthetic-nonce", " ".join(captured.output))
            send.side_effect = None
            for _ in range(2):
                call_command(
                    "resend_task_deliveries", "--unpublished", stdout=StringIO()
                )
            self.assertEqual(send.call_count, 2)
        delivery.refresh_from_db()
        self.assertIsNotNone(delivery.published_at)

    def test_dispatch_uses_celery_eta_and_worker_preserves_due_time(self):
        due_at = timezone.now() + timedelta(minutes=10)
        with patch.object(celery_app, "send_task") as send:
            delivery = worker_probe.using(run_after=due_at).enqueue("scheduled")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.kwargs["eta"], due_at)
        delivery.refresh_from_db()
        self.assertIsNotNone(delivery.published_at)
        self.assertFalse(execute_delivery(delivery.pk))
        TaskDelivery.objects.filter(pk=delivery.pk).update(
            run_after=due_at - timedelta(hours=1)
        )
        self.assertTrue(execute_delivery(delivery.pk))

    def test_dispatch_bounds_the_redis_reservation_for_a_long_schedule(self):
        now = timezone.now()
        due_at = now + timedelta(days=7)
        with (
            patch("core.celery_tasks.timezone.now", return_value=now),
            patch.object(celery_app, "send_task") as send,
        ):
            delivery = worker_probe.using(run_after=due_at).enqueue("scheduled")

        self.assertEqual(send.call_args.kwargs["eta"], now + timedelta(days=1))
        delivery.refresh_from_db()
        self.assertEqual(delivery.run_after, due_at)

    def test_celery_defers_early_deliveries_without_claiming_them(self):
        delivery = worker_probe.enqueue("scheduled")
        operation = celery_app.tasks[delivery.task_path]

        for remaining, maximum in (
            (timedelta(minutes=1), 60),
            (timedelta(days=7), 86400),
        ):
            with self.subTest(remaining=remaining):
                TaskDelivery.objects.filter(pk=delivery.pk).update(
                    run_after=Now() + remaining
                )
                with (
                    patch.object(operation, "signature_from_request") as defer,
                    self.assertRaises(Ignore),
                ):
                    operation.run(str(delivery.pk))
                defer.assert_called_once()
                defer.return_value.apply_async.assert_called_once_with()
                delay = defer.call_args.kwargs["countdown"]
                self.assertGreater(delay, 0)
                self.assertLessEqual(delay, maximum)
                delivery.refresh_from_db()
                self.assertEqual(delivery.status, TaskStatus.READY)
                self.assertIsNone(delivery.started_at)

    def test_task_and_application_write_commit_together(self):
        owner = get_user_model().objects.create_user(username="queue-owner")
        other = connection.copy()
        try:

            def visible_counts():
                with other.cursor() as cursor:
                    cursor.execute(
                        """SELECT
                            (SELECT count(*) FROM cases_case WHERE id = %s),
                            (SELECT count(*) FROM core_taskdelivery WHERE id = %s)
                        """,
                        [case.pk, result.pk],
                    )
                    return cursor.fetchone()

            def check_committed_records(*args, **kwargs):
                self.assertEqual(visible_counts(), (1, 1))

            with patch.object(
                celery_app, "send_task", side_effect=check_committed_records
            ) as send:
                with transaction.atomic():
                    case = Case.objects.create(
                        owner=owner, name="Synthetic queued work"
                    )
                    result = worker_probe.enqueue(str(case.pk))
                    self.assertEqual(visible_counts(), (0, 0))
                    send.assert_not_called()
                send.assert_called_once()
                result.refresh_from_db()
                self.assertIsNotNone(result.published_at)
        finally:
            other.close()

    def test_rollback_removes_task_and_application_write(self):
        owner = get_user_model().objects.create_user(username="rollback-owner")
        with (
            patch.object(celery_app, "send_task") as send,
            self.assertRaisesMessage(ValueError, "rollback"),
            transaction.atomic(),
        ):
            case = Case.objects.create(owner=owner, name="Rolled back")
            result = worker_probe.enqueue(str(case.pk))
            raise ValueError("rollback")
        send.assert_not_called()
        self.assertFalse(Case.objects.filter(pk=case.pk).exists())
        self.assertFalse(TaskDelivery.objects.filter(pk=result.id).exists())

    def test_failure_is_sanitized_and_never_reexecutes_the_same_delivery(self):
        delivery = worker_probe.enqueue("synthetic-nonce")
        with (
            patch("core.tasks.worker_probe", task(failing_probe)),
            self.assertLogs("core.task_delivery", "WARNING") as captured,
            self.assertRaisesMessage(
                TaskExecutionError, "Background task failed."
            ) as caught,
        ):
            execute_delivery(delivery.pk)
        self.assertNotIn("Synthetic task failure", str(caught.exception))
        self.assertNotIn("Synthetic task failure", " ".join(captured.output))
        self.assertNotIn("synthetic-nonce", " ".join(captured.output))
        self.assertFalse(execute_delivery(delivery.pk))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, TaskStatus.FAILED)
        self.assertIsNotNone(delivery.finished_at)
        self.assertIsNone(delivery.return_value)


class DiagnosticTests(TransactionTestCase):
    def test_read_only_analysis_diagnostic_distinguishes_run_and_queue_status(self):
        actor = get_user_model().objects.create_user(username="diagnostic-fixture")
        case = Case.objects.create(owner=actor, name="Synthetic private case title")
        run = AnalysisRun.objects.create(
            case=case,
            requested_by=actor,
            operation="entities",
            method_version="1",
            status="failed",
            error_code="processing_failed",
            parameters={"private": "synthetic evidence payload"},
        )
        delivery = process_analysis.enqueue(str(run.pk))
        TaskDelivery.objects.filter(pk=delivery.id).update(status=TaskStatus.SUCCESSFUL)
        unrelated = worker_probe.enqueue("synthetic unrelated payload")
        output = StringIO()
        call_command("check_task_worker", "--analysis-run", str(run.pk), stdout=output)
        self.assertIn(f"{run.pk}: failed (processing_failed)", output.getvalue())
        self.assertIn(f"{delivery.id}: SUCCESSFUL", output.getvalue())
        self.assertNotIn(str(unrelated.id), output.getvalue())
        self.assertNotIn("synthetic evidence payload", output.getvalue())
        self.assertNotIn(case.name, output.getvalue())
        self.assertEqual(TaskDelivery.objects.count(), 2)

    def test_probe_waits_for_worker_and_matches_result(self):
        output = StringIO()
        with patch(f"{COMMAND}.sleep", side_effect=finish_probe):
            call_command("check_task_worker", timeout=1, stdout=output)
        stored = TaskDelivery.objects.get()
        self.assertEqual(stored.status, TaskStatus.SUCCESSFUL)
        self.assertIn(str(stored.pk), output.getvalue())
        self.assertIn("OK", output.getvalue())
        self.assertNotIn(stored.return_value, output.getvalue())

    def test_probe_can_target_a_named_queue(self):
        output = StringIO()
        with patch(f"{COMMAND}.sleep", side_effect=finish_probe):
            call_command(
                "check_task_worker",
                "--queue-name",
                "analysis",
                timeout=1,
                stdout=output,
            )
        stored = TaskDelivery.objects.get()
        self.assertEqual(stored.queue_name, "analysis")
        self.assertEqual(stored.status, TaskStatus.SUCCESSFUL)
        self.assertIn("OK (analysis)", output.getvalue())

    def test_unknown_queue_does_not_enqueue(self):
        with self.assertRaisesMessage(CommandError, "Choose a configured queue"):
            call_command("check_task_worker", "--queue-name", "unknown")
        self.assertFalse(TaskDelivery.objects.exists())

    def test_queue_status_counts_due_and_delayed_work_without_exposing_payloads(self):
        now = timezone.now()
        immediate = worker_probe.enqueue("synthetic-private-payload")
        analysis_probe = worker_probe.using(queue_name="analysis")
        due = analysis_probe.using(run_after=now - timedelta(seconds=30)).enqueue("due")
        analysis_probe.using(run_after=now + timedelta(hours=1)).enqueue("delayed")
        running = analysis_probe.enqueue("running")
        recent = analysis_probe.enqueue("recent failure")
        older = analysis_probe.enqueue("older failure")
        TaskDelivery.objects.filter(pk__in=[immediate.id, due.id]).update(
            enqueued_at=now - timedelta(minutes=4)
        )
        TaskDelivery.objects.filter(pk=immediate.id).update(published_at=None)
        TaskDelivery.objects.filter(pk=due.id).update(published_at=now)
        TaskDelivery.objects.filter(pk=running.id).update(
            status=TaskStatus.RUNNING, started_at=now - timedelta(minutes=2)
        )
        for result, hours in ((recent, 1), (older, 25)):
            TaskDelivery.objects.filter(pk=result.id).update(
                status=TaskStatus.FAILED, finished_at=now - timedelta(hours=hours)
            )

        output = StringIO()
        with patch(f"{COMMAND}.timezone.now", return_value=now):
            call_command("check_task_worker", "--status", stdout=output)
        summary = output.getvalue()
        self.assertIn(
            "default: ready=1 unpublished=1 published=0 scheduled=0 "
            "running=0 failed_24h=0 oldest_ready=240s",
            summary,
        )
        self.assertIn(
            "analysis: ready=1 unpublished=0 published=1 scheduled=1 "
            "running=1 failed_24h=1 "
            "oldest_ready=30s oldest_running=120s",
            summary,
        )
        self.assertNotIn("synthetic-private-payload", summary)
        self.assertNotIn(str(immediate.id), summary)
        self.assertEqual(TaskDelivery.objects.count(), 6)

    def test_timeout_does_not_execute_probe_or_remove_it(self):
        with (
            patch(f"{COMMAND}.monotonic", side_effect=[0, 1]),
            self.assertRaisesMessage(CommandError, "timed out (READY)"),
        ):
            call_command("check_task_worker", timeout=1)
        stored = TaskDelivery.objects.get()
        self.assertEqual(stored.status, TaskStatus.READY)
        self.assertIsNone(stored.started_at)

    def test_failed_probe_does_not_print_error_payload(self):
        def finish_failed_probe(duration):
            with self.assertRaises(TaskExecutionError):
                finish_probe(duration)

        with (
            patch("core.tasks.worker_probe", task(failing_probe)),
            patch(f"{COMMAND}.sleep", side_effect=finish_failed_probe),
        ):
            with self.assertRaisesMessage(CommandError, "failed") as caught:
                call_command("check_task_worker", timeout=1)
        self.assertNotIn("Synthetic task failure", str(caught.exception))

    def test_mismatched_nonce_fails(self):
        with (
            patch(f"{COMMAND}.worker_probe", wraps=worker_probe) as probe,
            patch(f"{COMMAND}.sleep", side_effect=finish_probe),
        ):
            probe.enqueue.side_effect = lambda nonce: worker_probe.enqueue("wrong")
            with self.assertRaisesMessage(CommandError, "mismatch"):
                call_command("check_task_worker", timeout=1)

    def test_database_failure_has_a_safe_actionable_message(self):
        with patch(f"{COMMAND}.worker_probe", wraps=worker_probe) as probe:
            probe.enqueue.side_effect = OperationalError("synthetic-private-detail")
            with self.assertRaisesMessage(
                CommandError, "connectivity and migrations"
            ) as caught:
                call_command("check_task_worker")
        self.assertNotIn("synthetic-private-detail", str(caught.exception))

    def test_invalid_timeout_does_not_enqueue(self):
        for timeout in (0, -1):
            with (
                self.subTest(timeout=timeout),
                self.assertRaisesMessage(CommandError, "positive integer"),
            ):
                call_command("check_task_worker", timeout=timeout)
        self.assertFalse(TaskDelivery.objects.exists())


class TaskAdminTests(TestCase):
    def test_global_task_admin_is_not_registered_or_accessible(self):
        result = worker_probe.enqueue("synthetic-private-nonce")
        self.assertFalse(admin.site.is_registered(TaskDelivery))
        with self.assertRaises(NoReverseMatch):
            reverse("admin:core_taskdelivery_changelist")
        staff = get_user_model().objects.create_user(
            username="queue-staff", is_staff=True
        )
        staff.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="core", content_type__model="taskdelivery"
            )
        )
        superuser = get_user_model().objects.create_superuser(
            username="queue-superuser",
            email="operator@example.com",
            password="synthetic",
        )
        for user in (staff, superuser):
            verify_test_email(user)
            self.client.force_login(user)
            for suffix in ("", f"{result.id}/change/", f"{result.id}/history/"):
                with self.subTest(user=user.username, suffix=suffix):
                    response = self.client.get("/admin/core/taskdelivery/" + suffix)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotContains(
                        response, "synthetic-private-nonce", status_code=404
                    )


class WorkerPrivacyTests(SimpleTestCase):
    def test_worker_inspection_masks_broker_credentials(self):
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
from django.test import override_settings

broker_url = "redis://:synthetic-secret@127.0.0.1:6379/0"
with override_settings(CELERY_BROKER_URL=broker_url):
    from config.celery import app

    assert app.conf.broker_url == broker_url
    inspected = app.conf.table()
    assert "synthetic-secret" not in repr(inspected)
    assert "broker_url" in inspected and "SECRET_KEY" not in inspected
""",
            ],
            check=True,
            timeout=15,
        )

    def test_celery_logs_filter_private_urls(self):
        logger = logging.getLogger("celery")
        output = StringIO()
        with patch.object(logger.handlers[0], "stream", output):
            logger.warning("Worker URL /invitations/private-token/?private=value")
        self.assertIn("/invitations/[redacted]", output.getvalue())
        self.assertNotIn("private-token", output.getvalue())
        self.assertNotIn("private=value", output.getvalue())
