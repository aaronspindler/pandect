import logging
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch
from uuid import uuid4

from celery import signals
from celery.exceptions import Ignore
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone
from kombu.exceptions import OperationalError as BrokerError

from config.celery import app as celery_app
from core.analysis.tasks import process_analysis
from core.evidence_chat.tasks import process_chat_turn
from core.task_delivery import TaskStatus
from core.tasks import worker_probe


class BackgroundLoggingTests(TestCase):
    def setUp(self):
        self.console = StringIO()
        self.enterContext(
            patch.object(logging.getLogger("core").handlers[0], "stream", self.console)
        )

    def test_delivery_lifecycle_correlates_only_the_declared_model(self):
        turn_id, token = uuid4(), uuid4()
        with (
            patch.object(celery_app, "send_task"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            delivery = process_chat_turn.enqueue(
                turn_id=turn_id.hex.upper(), delivery_token=str(token)
            )
            probe = worker_probe.enqueue("synthetic-private-return-value")
        with patch("core.evidence_chat.tasks.process_turn"):
            for item in (delivery, probe):
                operation = celery_app.tasks[item.task_path]
                result = operation.apply(args=(str(item.pk),), task_id=str(item.pk))
                self.assertTrue(result.successful())
                self.assertIsNone(result.result)

        output = self.console.getvalue()
        records = [line for line in output.splitlines() if str(delivery.pk) in line]
        self.assertEqual(len(records), 3)
        for line, event in zip(
            records, ("published", "started", "completed"), strict=True
        ):
            self.assertIn(f"event={event}", line)
            self.assertIn(f"task={delivery.task_path}", line)
            self.assertIn(f"target=ChatTurn/{turn_id}", line)
            self.assertIn("queue=default", line)
        self.assertNotIn(str(token), output)
        self.assertNotIn("synthetic-private-return-value", output)
        probe.refresh_from_db()
        self.assertEqual(probe.return_value, "synthetic-private-return-value")

    def test_invalid_target_and_domain_exception_text_are_excluded(self):
        with (
            patch.object(celery_app, "send_task"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            delivery = process_analysis.enqueue("synthetic-private-target")
        with patch(
            "core.analysis.tasks.process_run",
            side_effect=RuntimeError("synthetic-private-domain-error"),
        ):
            operation = celery_app.tasks[delivery.task_path]
            result = operation.apply(args=(str(delivery.pk),), task_id=str(delivery.pk))

        self.assertTrue(result.failed())
        failed = next(
            line
            for line in self.console.getvalue().splitlines()
            if "event=failed" in line
        )
        self.assertIn(str(delivery.pk), failed)
        self.assertIn("target=-", failed)
        self.assertIn("exception_type=RuntimeError", failed)
        self.assertNotIn("synthetic-private-", self.console.getvalue())

    def test_broker_failure_reports_safe_metadata_and_keeps_delivery_ready(self):
        with (
            patch.object(
                celery_app,
                "send_task",
                side_effect=BrokerError("synthetic-private-broker-error"),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            delivery = worker_probe.enqueue("synthetic-private-nonce")

        output = self.console.getvalue()
        self.assertIn("event=publish_failed", output)
        self.assertIn(str(delivery.pk), output)
        self.assertNotIn("synthetic-private-", output)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, TaskStatus.READY)
        self.assertIsNone(delivery.published_at)

    def test_scheduled_delivery_logs_eligibility_and_successful_deferral(self):
        run_after = timezone.now() + timedelta(days=2)
        with (
            patch.object(celery_app, "send_task") as send,
            self.captureOnCommitCallbacks(execute=True),
        ):
            delivery = worker_probe.using(run_after=run_after).enqueue(
                "synthetic-nonce"
            )
        self.assertLess(send.call_args.kwargs["eta"], run_after)
        operation = celery_app.tasks[delivery.task_path]
        with (
            patch.object(operation, "signature_from_request") as defer,
            self.assertRaises(Ignore),
        ):
            operation.run(str(delivery.pk))
        defer.return_value.apply_async.assert_called_once_with()

        output = self.console.getvalue()
        self.assertIn(f"scheduled_for={run_after.isoformat()}", output)
        self.assertIn(f"event=deferred delivery_id={delivery.pk}", output)
        self.assertNotIn("event=started", output)

    def test_database_retry_only_passes_a_safe_reason_to_celery(self):
        delivery_id = str(uuid4())
        operation = celery_app.tasks[worker_probe.module_path]
        receiver = Mock()
        signals.task_retry.connect(receiver, sender=operation, weak=False)
        self.addCleanup(signals.task_retry.disconnect, receiver, sender=operation)
        with patch(
            "core.celery_tasks.execute_delivery",
            side_effect=[OperationalError("synthetic-private-database-error"), True],
        ) as execute:
            result = operation.apply(args=(delivery_id,), task_id=delivery_id)

        self.assertTrue(result.successful())
        self.assertEqual(execute.call_count, 2)
        receiver.assert_called_once()
        reason = str(receiver.call_args.kwargs["reason"])
        self.assertIn("Database temporarily unavailable", reason)
        output = self.console.getvalue()
        self.assertIn(
            f"event=retrying delivery_id={delivery_id} reason=database", output
        )
        self.assertNotIn("synthetic-private-", reason + output)
