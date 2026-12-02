from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from kombu.exceptions import OperationalError as BrokerOperationalError

from config.celery import app as celery_app
from core.task_delivery import TaskDelivery, TaskStatus
from core.tasks import worker_probe


class TaskDeliveryCommandTests(TestCase):
    def test_resend_sends_only_an_unstarted_delivery_with_its_original_id(self):
        pending = worker_probe.enqueue("pending")
        started = worker_probe.enqueue("started")
        now = timezone.now()
        TaskDelivery.objects.filter(pk__in=[pending.pk, started.pk]).update(
            published_at=now
        )
        TaskDelivery.objects.filter(pk=started.pk).update(
            status=TaskStatus.RUNNING, started_at=now
        )

        with patch.object(celery_app, "send_task") as send:
            call_command(
                "resend_task_deliveries",
                "--delivery-id",
                str(pending.pk),
                stdout=StringIO(),
            )
            with self.assertRaises(CommandError):
                call_command("resend_task_deliveries", "--delivery-id", str(started.pk))

        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["task_id"], str(pending.pk))
        pending.refresh_from_db()
        self.assertGreater(pending.published_at, now)
        started.refresh_from_db()
        self.assertEqual(started.published_at, now)

    def test_resend_unpublished_includes_scheduled_work_and_excludes_sent_work(self):
        now = timezone.now()
        scheduled = worker_probe.using(run_after=now + timedelta(minutes=15)).enqueue(
            "scheduled"
        )
        sent = worker_probe.enqueue("previously sent")
        started = worker_probe.enqueue("already started")
        TaskDelivery.objects.filter(pk=sent.pk).update(published_at=now)
        TaskDelivery.objects.filter(pk=started.pk).update(
            status=TaskStatus.RUNNING, started_at=now
        )

        with patch.object(celery_app, "send_task") as send:
            call_command("resend_task_deliveries", "--unpublished", stdout=StringIO())

        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["task_id"], str(scheduled.pk))
        self.assertEqual(send.call_args.kwargs["eta"], scheduled.run_after)
        scheduled.refresh_from_db()
        self.assertIsNotNone(scheduled.published_at)

    def test_resend_stops_after_broker_failure_and_keeps_unpublished_rows(self):
        first = worker_probe.enqueue("first")
        second = worker_probe.enqueue("second")
        with (
            patch.object(
                celery_app, "send_task", side_effect=BrokerOperationalError()
            ) as send,
            self.assertLogs("core", "WARNING"),
            self.assertRaises(CommandError),
        ):
            call_command("resend_task_deliveries", "--unpublished", stdout=StringIO())

        send.assert_called_once()
        self.assertSetEqual(
            set(
                TaskDelivery.objects.filter(
                    status=TaskStatus.READY, published_at__isnull=True
                ).values_list("pk", flat=True)
            ),
            {first.pk, second.pk},
        )

    def test_prune_dry_run_and_retention_leave_unfinished_work_intact(self):
        succeeded = worker_probe.enqueue("old successful delivery")
        recent = worker_probe.enqueue("recently failed delivery")
        pending = worker_probe.enqueue("unstarted delivery")
        TaskDelivery.objects.filter(pk=succeeded.pk).update(
            status=TaskStatus.SUCCESSFUL,
            finished_at=timezone.now() - timedelta(days=15),
        )
        TaskDelivery.objects.filter(pk=recent.pk).update(
            status=TaskStatus.FAILED,
            finished_at=timezone.now() - timedelta(days=29),
        )
        TaskDelivery.objects.filter(pk=pending.pk).update(
            enqueued_at=timezone.now() - timedelta(days=90)
        )

        output = StringIO()
        call_command("prune_task_deliveries", "--dry-run", stdout=output)
        self.assertIn("Eligible finished deliveries: 1", output.getvalue())
        self.assertEqual(TaskDelivery.objects.count(), 3)
        call_command("prune_task_deliveries", stdout=StringIO())
        self.assertSetEqual(
            set(TaskDelivery.objects.values_list("pk", flat=True)),
            {recent.pk, pending.pk},
        )
