"""Exercise admission with retained state and synthetic inputs."""

from datetime import timedelta
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from core.analysis.batch_submission import start_case_analysis
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.services import start_run
from core.models import AnalysisRun, CaseAnalysisBatch, TaskDelivery, UsageBudget
from core.tests.testing import EvidenceTestMixin
from core.usage_budget import reserve, reserve_request
from text.models import TextEvidence


class AnalysisCapacityTests(EvidenceTestMixin, TestCase):
    def test_case_limit_preserves_installation_and_account_capacity(self):
        self.assertFalse(
            reserve_request(
                "synthetic",
                self.owner.pk,
                self.case.pk,
                installation_limit=2,
                account_limit=1,
                case_limit=0,
                window=timedelta(minutes=1),
            )
        )
        self.assertFalse(
            UsageBudget.objects.filter(scope__startswith="synthetic-").exists()
        )

    def test_manual_batch_rejection_leaves_no_job_or_delivery(self):
        self.assertTrue(
            reserve(
                "analysis-batch-submissions",
                self.owner.pk,
                amount=100,
                limit=100,
                window=timedelta(days=1),
            )
        )
        with self.assertRaisesMessage(ValidationError, "submission limit"):
            start_case_analysis(
                self.owner,
                self.case.pk,
                submission_id=uuid4(),
                scope={"type": "reprocess"},
            )
        self.assertFalse(CaseAnalysisBatch.objects.exists())
        self.assertFalse(TaskDelivery.objects.exists())

    def test_active_limit_preserves_idempotent_retry(self):
        source = TextEvidence.objects.create(
            case=self.case, uploaded_by=self.owner, title="Synthetic", body="Text"
        )
        selections = [{"kind": "text", "id": str(source.pk)}]
        run, _ = start_run(self.owner, self.case.pk, "entities", selections)
        AnalysisRun.objects.bulk_create(
            [
                AnalysisRun(
                    case=self.case, requested_by=self.owner, operation="entities"
                )
                for _ in range(63)
            ]
        )
        before = TaskDelivery.objects.count()
        with self.assertRaisesMessage(AnalysisError, "analysis_capacity"):
            start_run(self.owner, self.case.pk, "entities", selections)
        existing, created = start_run(
            self.owner,
            self.case.pk,
            "entities",
            selections,
            submission_id=run.submission_id,
        )
        self.assertEqual(existing.pk, run.pk)
        self.assertFalse(created)
        self.assertEqual(TaskDelivery.objects.count(), before)
        EmailAddress.objects.create(
            user=self.owner, email="owner@example.test", verified=True
        )
        batch = CaseAnalysisBatch.objects.create(
            case=self.case, requested_by=self.owner
        )
        self.assertEqual(
            prepare_case_analysis_batch(batch.pk, defer_for_capacity=True), "queued"
        )
        batch.refresh_from_db()
        self.assertEqual(batch.processed_sources, 0)
        self.assertIsNone(batch.source_cursor)
        self.assertGreater(
            TaskDelivery.objects.get(
                task_path="core.analysis.tasks.prepare_case_analysis",
                args_kwargs={"args": [str(batch.pk)], "kwargs": {}},
            ).run_after,
            timezone.now(),
        )

    def test_budget_changes_are_bounded_per_subject(self):
        window = timedelta(days=1)
        self.assertTrue(
            reserve("test", self.owner.pk, amount=2, limit=3, window=window)
        )
        self.assertFalse(
            reserve("test", self.owner.pk, amount=2, limit=3, window=window)
        )
        self.assertTrue(reserve("test", self.owner.pk, limit=3, window=window))
        self.assertFalse(reserve("test", self.owner.pk, limit=3, window=window))
        self.assertTrue(reserve("test", self.case.pk, limit=3, window=window))
