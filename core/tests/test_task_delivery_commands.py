from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from core.task_delivery import TaskDelivery, TaskStatus
from core.tasks import worker_probe


class TaskDeliveryCommandTests(TestCase):
    def test_republish_resets_only_an_unstarted_delivery(self):
        pending = worker_probe.enqueue("pending")
        started = worker_probe.enqueue("started")
        now = timezone.now()
        TaskDelivery.objects.filter(pk__in=[pending.pk, started.pk]).update(
            published_at=now
        )
        TaskDelivery.objects.filter(pk=started.pk).update(
            status=TaskStatus.RUNNING, started_at=now
        )

        call_command(
            "publish_task_deliveries", "--republish", str(pending.pk), stdout=StringIO()
        )
        pending.refresh_from_db()
        self.assertIsNone(pending.published_at)
        with self.assertRaises(CommandError):
            call_command("publish_task_deliveries", "--republish", str(started.pk))
        started.refresh_from_db()
        self.assertEqual(started.published_at, now)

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
