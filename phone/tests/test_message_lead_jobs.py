"""Approved release discovery, incremental message coverage and recovery."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.analysis_settings import _publish_change
from config.celery import app as celery_app
from core.analysis.approval import approve_scopes, revoke_case_execution
from core.analysis.automatic import start_added_evidence_analysis
from core.analysis.bulk import prepare_case_analysis_batch, resume_case_analysis
from core.analysis.execution import (
    case_execution_grant,
    snapshot_execution,
    transfer_scope,
)
from core.analysis.retries import failed_checks, retry_analysis
from core.analysis.tests.test_gateway import CONFIG
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisRun, CaseAnalysisBatch
from core.task_delivery import (
    TaskDelivery,
    TaskExecutionError,
    TaskStatus,
    execute_delivery,
)
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person
from phone.message_lead_jobs import (
    DELIVERY_LEASE,
    OPERATION,
    check_message_lead_progress,
    discover_message_lead_cases,
    start_message_lead_case,
    wake_message_lead_scan,
)
from phone.models import TextMessageEvidence


class WorkerLost(BaseException):
    """A worker that disappears without recording ordinary task failure."""


@override_settings(PANDECT_AI_GATEWAY=CONFIG)
class MessageLeadScanTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.other_person = Person.objects.create(case=self.case, first_name="Blair")
        self.batches = CaseAnalysisBatch.objects.filter(
            case=self.case, scope__type=OPERATION
        )
        self.runs = AnalysisRun.objects.filter(case=self.case, operation=OPERATION)

    def message(self, *, hours=0, body="Call me instead."):
        return TextMessageEvidence.objects.create(
            case=self.case,
            sender=self.person,
            recipient=self.other_person,
            uploaded_by=self.users["owner"],
            title="Synthetic message",
            body=body,
            occurred_at=datetime(2026, 2, 5, tzinfo=UTC) + timedelta(hours=hours),
        )

    def approve(self, *, publish=True):
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        route = snapshot_execution(OPERATION, {}, case=self.case)
        approve_scopes(self.case, self.case.owner, [transfer_scope(OPERATION, route)])
        if publish:
            _publish_change(self.case)

    def release(self):
        call_command("queue_message_lead_scans", verbosity=0)
        handoffs = TaskDelivery.objects.ready().filter(
            task_path__in=(
                discover_message_lead_cases.module_path,
                start_message_lead_case.module_path,
            )
        )
        for _ in range(10):
            if not (delivery := handoffs.first()):
                return
            execute_delivery(delivery.pk)
        self.fail("Release discovery did not finish.")

    def test_old_text_approval_waits_for_the_owners_message_lead_grant(self):
        self.message()
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        content_route = snapshot_execution("content_events", {}, case=self.case)
        approve_scopes(
            self.case,
            self.case.owner,
            [transfer_scope("content_events", content_route)],
        )
        self.release()
        self.assertFalse(self.batches.exists())
        self.assertTrue(
            case_execution_grant(self.case, "content_events", content_route)
        )

        self.login("owner")
        settings = self.client.get(reverse("cases:case_settings", args=[self.case.pk]))
        endpoint = reverse("cases:case_ai_settings", args=[self.case.pk])
        review = self.client.post(
            endpoint,
            {
                "action": "review_current",
                "confirmation": settings.context["ai_settings_form"][
                    "confirmation"
                ].value(),
            },
        )
        message_scope = next(
            row for row in review.context["destinations"] if row.get("purpose_label")
        )
        self.assertContains(review, "checks existing and newly retained messages")
        self.assertContains(
            review, "message text, reported times and participant references"
        )
        response = self.client.post(
            endpoint,
            dict(review.context["proposal"])
            | {
                "action": "approve",
                "review_confirmation": review.context["review_confirmation"],
                "allow": [message_scope["scope_id"]],
            },
        )
        self.assertEqual(response.status_code, 302)
        self.case.refresh_from_db()
        self.assertTrue(
            case_execution_grant(self.case, "content_events", content_route)
        )
        self.assertEqual(prepare_case_analysis_batch(self.batches.get().pk), "complete")
        self.assertEqual(self.runs.count(), 1)

    def test_exhausted_database_retries_leave_a_failed_delivery(self):
        delivery = start_message_lead_case.enqueue(str(self.case.pk))
        delivery.published_at = timezone.now()
        delivery.save(update_fields=("published_at",))
        celery_app.loader.import_default_modules()
        worker_task = celery_app.tasks[delivery.task_path]
        worker_task.push_request(retries=worker_task.max_retries)
        try:
            with (
                patch(
                    "phone.message_lead_jobs.wake_message_lead_scan",
                    side_effect=OperationalError("synthetic database failure"),
                ),
                self.assertRaises(TaskExecutionError),
            ):
                worker_task.run(str(delivery.pk))
        finally:
            worker_task.pop_request()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, TaskStatus.FAILED)
        self.assertIsNone(delivery.started_at)
        self.assertIsNotNone(delivery.finished_at)
        self.assertFalse(execute_delivery(delivery.pk))

    @patch("phone.message_lead_jobs.CASES_PER_STEP", 1)
    def test_release_redelivery_resumes_first_page_and_case_handoffs(self):
        self.message()
        self.approve(publish=False)
        self.other_case.external_ai_enabled = True
        self.other_case.save(update_fields=["external_ai_enabled"])
        call_command("queue_message_lead_scans", verbosity=0)
        pages = TaskDelivery.objects.filter(
            task_path=discover_message_lead_cases.module_path
        )
        wakes = TaskDelivery.objects.filter(
            task_path=start_message_lead_case.module_path
        )
        first = pages.get()
        for reason, after_insert in (
            (WorkerLost, False),
            (WorkerLost, True),
            (OperationalError, True),
        ):

            def interrupt(case_id, reason=reason, after_insert=after_insert):
                if after_insert:
                    start_message_lead_case.enqueue(case_id)
                raise reason

            with (
                patch("phone.message_lead_jobs.start_message_lead_case") as handoff,
                self.assertRaises(reason),
            ):
                handoff.enqueue.side_effect = interrupt
                execute_delivery(first.pk)
            first.refresh_from_db()
            self.assertEqual((first.status, first.started_at), (TaskStatus.READY, None))
            self.assertFalse(wakes.exists())
            self.assertEqual(pages.count(), 1)

        self.assertTrue(execute_delivery(first.pk))
        self.assertFalse(execute_delivery(first.pk))
        self.assertTrue(execute_delivery(pages.ready().get().pk))
        self.assertCountEqual(
            [
                payload["args"][0]
                for payload in wakes.values_list("args_kwargs", flat=True)
            ],
            [str(self.case.pk), str(self.other_case.pk)],
        )
        wake = wakes.get(args_kwargs={"args": [str(self.case.pk)], "kwargs": {}})

        def lose_worker_after_case_work(case_id):
            wake_message_lead_scan(case_id)
            raise WorkerLost

        with (
            patch(
                "phone.message_lead_jobs.wake_message_lead_scan",
                side_effect=lose_worker_after_case_work,
            ),
            self.assertRaises(WorkerLost),
        ):
            execute_delivery(wake.pk)
        self.assertTrue(wakes.ready().filter(pk=wake.pk).exists())
        self.assertFalse(self.batches.exists())
        self.assertTrue(execute_delivery(wake.pk))
        self.assertFalse(execute_delivery(wake.pk))
        self.assertEqual(self.batches.count(), 1)

    @patch("phone.message_lead_jobs.CASES_PER_STEP", 1)
    def test_case_failure_is_terminal_and_cannot_block_later_pages(self):
        self.approve(publish=False)
        self.other_case.external_ai_enabled = True
        self.other_case.save(update_fields=["external_ai_enabled"])
        first = discover_message_lead_cases.enqueue()
        execute_delivery(first.pk)
        wakes = TaskDelivery.objects.filter(
            task_path=start_message_lead_case.module_path
        )
        failed = wakes.ready().get()
        with (
            patch(
                "phone.message_lead_jobs.wake_message_lead_scan",
                side_effect=RuntimeError("private case failure"),
            ),
            self.assertLogs("core.task_delivery", "WARNING"),
            self.assertRaises(TaskExecutionError),
        ):
            execute_delivery(failed.pk)
        self.assertFalse(execute_delivery(failed.pk))
        self.assertEqual(wakes.get().status, TaskStatus.FAILED)
        next_page = TaskDelivery.objects.ready().get(
            task_path=discover_message_lead_cases.module_path
        )
        self.assertTrue(execute_delivery(next_page.pk))
        self.assertTrue(execute_delivery(wakes.ready().get().pk))
        self.assertEqual(wakes.count(), 2)
        self.assertEqual(wakes.filter(status=TaskStatus.SUCCESSFUL).count(), 1)
        self.assertFalse(wakes.ready().exists())

    def test_release_finds_only_approved_case_and_intake_extends_existing_cursor(self):
        self.message()
        self.release()
        self.assertFalse(self.batches.exists())
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        self.release()
        self.assertFalse(self.batches.exists())
        self.approve(publish=False)
        self.release()
        self.release()
        batch = self.batches.get()
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        self.assertEqual(self.runs.count(), 1)
        self.assertEqual(
            set(batch.runs.values_list("operation", flat=True)), {OPERATION}
        )

        late = self.message(hours=-7)
        start_added_evidence_analysis(
            self.users["editor"], self.case.pk, "text-message", late.pk
        )
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        batch.refresh_from_db()
        self.assertEqual(batch.processed_sources, 2)
        self.assertEqual(self.batches.count(), 1)
        self.assertEqual(self.runs.count(), 2)
        self.assertTrue(
            self.runs.filter(parameters__focus_message=str(late.pk)).exists()
        )

    @patch("phone.message_lead_jobs.MESSAGES_PER_STEP", 1)
    def test_interrupted_preparation_resumes_once_per_focus(self):
        first = self.message()
        self.message()
        self.approve()
        batch = self.batches.get()
        scope = batch.scope
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "queued")
        batch.refresh_from_db()
        self.assertEqual(batch.source_cursor, first.pk)
        self.assertEqual(
            batch.source_checkpoint, {"time": first.created_at.isoformat()}
        )
        self.assertEqual(batch.scope, scope)
        deliveries = TaskDelivery.objects.filter(
            task_path="core.analysis.tasks.prepare_case_analysis",
            args_kwargs={"args": [str(batch.pk)], "kwargs": {}},
        )
        deliveries.update(status=TaskStatus.RUNNING)
        self.release()
        wake_message_lead_scan(self.case.pk)
        self.assertEqual(deliveries.ready().count(), 1)
        execute_delivery(deliveries.ready().get().pk)
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        self.assertEqual(self.runs.count(), 2)
        self.assertEqual(
            len(set(self.runs.values_list("parameters__focus_message", flat=True))), 2
        )

    @patch("phone.message_lead_jobs.MESSAGES_PER_STEP", 1)
    def test_revoked_grant_prevents_outbound_and_reapproval_resumes_missing_work(self):
        first = self.message()
        pending = self.message()
        self.message()
        self.approve()
        initial = self.batches.get()
        prepare_case_analysis_batch(initial.pk)
        # A published focus remains covered across changes of approval.
        finished = self.runs.get(parameters__focus_message=str(first.pk))
        with patch(
            "core.analysis.gateway.GatewayClient.infer", return_value={"items": []}
        ):
            process_run(finished.pk)
        finished.refresh_from_db()
        self.assertEqual(finished.status, AnalysisRun.Status.EMPTY)
        prepare_case_analysis_batch(initial.pk)
        abandoned = self.runs.get(parameters__focus_message=str(pending.pk))

        revoke_case_execution(self.case)
        self.case.external_ai_enabled = False
        _publish_change(self.case)
        self.assertEqual(prepare_case_analysis_batch(initial.pk), "execution_changed")
        with patch("core.analysis.gateway.GatewayClient.infer") as inference:
            self.assertIn(
                process_run(abandoned.pk),
                {"execution_changed", "external_processing_not_approved"},
            )
            inference.assert_not_called()
        self.approve()
        resumed = self.batches.exclude(pk=initial.pk).get()
        for _ in range(4):
            if prepare_case_analysis_batch(resumed.pk) == "complete":
                break
        self.assertEqual(
            self.runs.filter(parameters__focus_message=str(first.pk)).count(), 1
        )
        self.assertEqual(set(resumed.runs.values_list("status", flat=True)), {"queued"})
        self.assertEqual(resumed.runs.count(), 2)
        # A manual retry made from the old failure reuses the active approved check.
        restored, created, error = retry_analysis(
            self.users["editor"], self.case.pk, abandoned.pk, submission_id=uuid4()
        )
        self.assertEqual((created, error), (False, ""))
        self.assertEqual(restored.batch_id, resumed.pk)
        self.assertEqual(restored.previous_run_id, abandoned.pk)
        with patch(
            "core.analysis.gateway.GatewayClient.infer", return_value={"items": []}
        ):
            process_run(restored.pk)
        again, created, error = retry_analysis(
            self.users["editor"], self.case.pk, abandoned.pk, submission_id=uuid4()
        )
        self.assertEqual((again.pk, created, error), (restored.pk, False, ""))
        self.assertFalse(failed_checks(self.case).filter(pk=abandoned.pk).exists())
        self.login("viewer")
        page = self.client.get(
            reverse("core:analysis:processing", args=[self.case.pk]),
            {"batch": resumed.pk},
        )
        self.assertContains(page, "Message lead scan")

    def test_unrelated_ai_settings_preserve_cursor_and_queued_attempt(self):
        self.message()
        self.approve()
        batch = self.batches.get()
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        batch.refresh_from_db()
        cursor = batch.source_cursor
        self.case.external_analysis_efforts = {"content_events": "low"}
        _publish_change(self.case)
        self.assertEqual(self.batches.count(), 1)
        batch.refresh_from_db()
        self.assertEqual((batch.status, batch.source_cursor), ("complete", cursor))
        with patch(
            "core.analysis.gateway.GatewayClient.infer", return_value={"items": []}
        ) as infer:
            run = self.runs.get()
            process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "empty")
        infer.assert_called_once()

    def test_completed_message_lead_can_be_run_again_with_same_inputs(self):
        self.message()
        self.approve()
        prepare_case_analysis_batch(self.batches.get().pk)
        prior = self.runs.get()
        with patch(
            "core.analysis.gateway.GatewayClient.infer", return_value={"items": []}
        ):
            process_run(prior.pk)
        self.login("editor")
        response = self.client.post(
            reverse("core:analysis:retry", args=[self.case.pk, prior.pk]),
            {"submission_id": uuid4()},
        )
        self.assertEqual(response.status_code, 302)
        rerun = self.runs.get(previous_run=prior)
        self.assertEqual((rerun.status, rerun.inputs), ("queued", prior.inputs))

    def test_retry_reselects_active_comparisons_after_archive(self):
        comparison = self.message()
        focus = self.message()
        self.approve()
        prepare_case_analysis_batch(self.batches.get().pk)
        prior = self.runs.get(parameters__focus_message=str(focus.pk))
        self.assertIn(
            str(comparison.pk), [source["evidence_id"] for source in prior.inputs]
        )
        set_evidence_archive(
            self.case.owner, self.case.pk, "text-message", comparison.pk, archived=True
        )
        self.assertEqual(process_run(prior.pk), "source_archived")

        self.login("editor")
        detail = self.client.get(
            reverse("core:analysis:detail", args=[self.case.pk, prior.pk])
        )
        self.assertContains(detail, "Start another run with active messages")
        response = self.client.post(
            reverse("core:analysis:retry", args=[self.case.pk, prior.pk]),
            {"submission_id": uuid4()},
        )
        self.assertEqual(response.status_code, 302)
        retry = self.runs.get(previous_run=prior)
        self.assertEqual(
            [source["evidence_id"] for source in retry.inputs], [str(focus.pk)]
        )
        self.assertEqual(retry.status, "queued")

    def test_late_retention_timestamp_and_restore_do_not_skip_newly_available_focuses(
        self,
    ):
        archived = self.message()
        set_evidence_archive(
            self.case.owner, self.case.pk, "text-message", archived.pk, archived=True
        )
        initial = self.message()
        self.approve()
        batch = self.batches.get()
        prepare_case_analysis_batch(batch.pk)
        self.assertEqual(self.runs.count(), 1)

        late = self.message()
        TextMessageEvidence.objects.filter(pk=late.pk).update(
            created_at=initial.created_at - timedelta(hours=1)
        )
        start_added_evidence_analysis(
            self.users["editor"], self.case.pk, "text-message", late.pk
        )
        prepare_case_analysis_batch(batch.pk)
        set_evidence_archive(
            self.case.owner, self.case.pk, "text-message", archived.pk, archived=False
        )
        prepare_case_analysis_batch(batch.pk)
        self.assertCountEqual(
            self.runs.values_list("parameters__focus_message", flat=True),
            [str(archived.pk), str(initial.pk), str(late.pk)],
        )
        batch.refresh_from_db()
        self.assertEqual(batch.processed_sources, 3)

    def test_stalled_attempt_is_fenced_and_retried_at_most_once(self):
        self.message()
        self.approve()
        batch = self.batches.get()
        prepare_case_analysis_batch(batch.pk)
        expired = timezone.now() - DELIVERY_LEASE - timedelta(minutes=1)
        first = self.runs.get()
        self.runs.update(status="running", started_at=expired)
        check_message_lead_progress.call(str(batch.pk))
        first.refresh_from_db()
        self.assertEqual(
            (first.status, first.error_code), ("failed", "message_lead_interrupted")
        )
        replacement = self.runs.get(previous_run=first)
        self.assertEqual(replacement.inputs, first.inputs)
        self.runs.filter(pk=replacement.pk).update(status="running", started_at=expired)
        check_message_lead_progress.call(str(batch.pk))
        self.assertEqual(
            list(self.runs.values_list("status", flat=True)), ["failed", "failed"]
        )

    def test_reapproval_replacement_retains_one_interruption_retry(self):
        self.message()
        self.approve()
        batch = self.batches.get()
        prepare_case_analysis_batch(batch.pk)
        prior = self.runs.get()
        self.runs.update(status="failed", error_code="gateway_unavailable")
        revoke_case_execution(self.case)
        self.approve()
        new_batch = self.batches.exclude(pk=batch.pk).get()
        prepare_case_analysis_batch(new_batch.pk)
        replacement = self.runs.get(previous_run=prior)
        expired = timezone.now() - DELIVERY_LEASE - timedelta(minutes=1)
        self.runs.filter(pk=replacement.pk).update(status="running", started_at=expired)
        check_message_lead_progress.call(str(new_batch.pk))
        retry = self.runs.get(previous_run=replacement)
        self.runs.filter(pk=retry.pk).update(status="running", started_at=expired)
        check_message_lead_progress.call(str(new_batch.pk))
        self.assertEqual(self.runs.count(), 3)
        retry.refresh_from_db()
        self.assertEqual(retry.error_code, "message_lead_interrupted")

    def test_interrupted_watchdog_redelivery_commits_one_retry_and_one_successor(self):
        self.message()
        self.approve()
        batch = self.batches.get()
        prepare_case_analysis_batch(batch.pk)
        expired = timezone.now() - DELIVERY_LEASE - timedelta(minutes=1)
        stalled = self.runs.get()
        self.runs.update(status="running", started_at=expired)
        watchdogs = TaskDelivery.objects.filter(
            task_path=check_message_lead_progress.module_path,
            args_kwargs={"args": [str(batch.pk)], "kwargs": {}},
        )
        watchdogs.update(run_after=expired)
        original = watchdogs.ready().get()
        # Interrupt the handoff after the replacement model attempt is written.
        with (
            patch("phone.message_lead_jobs._ensure_delivery", side_effect=WorkerLost),
            self.assertRaises(WorkerLost),
        ):
            execute_delivery(original.pk)
        self.assertEqual(watchdogs.ready().get().pk, original.pk)
        self.assertEqual(self.runs.get().status, "running")
        self.assertTrue(execute_delivery(original.pk))
        self.assertFalse(execute_delivery(original.pk))
        retry = self.runs.get(previous_run=stalled)
        self.assertEqual(retry.status, "queued")
        self.assertEqual(self.runs.count(), 2)
        self.assertEqual(watchdogs.filter(status=TaskStatus.SUCCESSFUL).count(), 1)
        self.assertGreater(
            watchdogs.get(status=TaskStatus.READY).run_after, timezone.now()
        )

    def test_resume_failed_preparation_restores_its_retired_watchdog(self):
        self.message()
        self.approve()
        batch = self.batches.get()
        prepare = TaskDelivery.objects.filter(
            task_path="core.analysis.tasks.prepare_case_analysis",
            args_kwargs={"args": [str(batch.pk)], "kwargs": {}},
        )
        with patch(
            "phone.message_lead_jobs.prepare_message_lead_step",
            side_effect=RuntimeError,
        ):
            execute_delivery(prepare.ready().get().pk)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "failed")
        watchdogs = TaskDelivery.objects.filter(
            task_path=check_message_lead_progress.module_path, status=TaskStatus.READY
        )
        watchdogs.update(run_after=timezone.now() - timedelta(minutes=1))
        self.assertTrue(execute_delivery(watchdogs.get().pk))
        self.assertFalse(watchdogs.exists())
        for expected in (True, False):
            _, resumed = resume_case_analysis(self.case.owner, self.case.pk, batch.pk)
            self.assertIs(resumed, expected)
        self.assertEqual(prepare.ready().count(), 1)
        self.assertGreater(watchdogs.get().run_after, timezone.now())

    def test_manual_retry_after_reapproval_rearms_retired_batch_monitor(self):
        self.message()
        self.approve()
        batch = self.batches.get()
        prepare_case_analysis_batch(batch.pk)
        first = self.runs.get()
        self.runs.update(status="failed", error_code="gateway_unavailable")
        watchdogs = TaskDelivery.objects.filter(
            task_path=check_message_lead_progress.module_path, status=TaskStatus.READY
        )
        watchdogs.update(run_after=timezone.now() - timedelta(minutes=1))
        self.assertTrue(execute_delivery(watchdogs.get().pk))
        self.assertFalse(watchdogs.exists())
        revoke_case_execution(self.case)
        self.approve(publish=False)
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, first.pk
        )
        self.assertEqual((created, error, retry.batch_id), (True, "", batch.pk))
        # The watchdog monitors this attempt under its current grant even though
        # the original preparation was approved under a previous revision.
        self.runs.filter(pk=retry.pk).update(
            status="running",
            started_at=timezone.now() - DELIVERY_LEASE - timedelta(minutes=1),
        )
        watchdogs.update(run_after=timezone.now() - timedelta(minutes=1))
        self.assertTrue(execute_delivery(watchdogs.get().pk))
        retry.refresh_from_db()
        self.assertEqual(
            (retry.status, retry.error_code), ("failed", "message_lead_interrupted")
        )
        self.assertEqual(self.runs.count(), 2)
        self.assertFalse(watchdogs.exists())

    def test_orphaned_run_that_never_claimed_its_domain_record_is_redelivered(self):
        self.message()
        self.approve()
        batch = self.batches.get()
        prepare_case_analysis_batch(batch.pk)
        run = self.runs.get()
        deliveries = TaskDelivery.objects.filter(
            task_path="core.analysis.tasks.process_analysis",
            args_kwargs={"args": [str(run.pk)], "kwargs": {}},
        )
        deliveries.update(
            status=TaskStatus.RUNNING,
            started_at=timezone.now() - DELIVERY_LEASE - timedelta(minutes=1),
        )
        check_message_lead_progress.call(str(batch.pk))
        check_message_lead_progress.call(str(batch.pk))
        self.assertEqual(deliveries.ready().count(), 1)
        self.assertEqual(deliveries.ready().get().queue_name, "analysis")
        self.assertEqual(self.runs.count(), 1)

    def test_oversized_focus_is_counted_and_smaller_message_still_gets_queued(self):
        self.message(body="x" * 32001)
        good = self.message()
        self.approve()
        batch = self.batches.get()
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        batch.refresh_from_db()
        self.assertEqual((batch.processed_sources, batch.unavailable_sources), (2, 1))
        self.assertEqual(self.runs.get().parameters["focus_message"], str(good.pk))
