"""Admission for investigator submissions and shared external inference."""

from datetime import timedelta

from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError, error_message
from core.models import AnalysisRun, CaseAnalysisBatch
from core.usage_budget import CapacityLock, lock_capacity, reserve


def queue_has_capacity(actor, case):
    active = AnalysisRun.objects.filter(status__in=("queued", "running")).order_by()
    for runs, limit in (
        (active.filter(requested_by=actor), 64),
        (active.filter(case=case), 100),
        (active, 1000),
    ):
        if runs.values("pk")[:limit].count() >= limit:
            return False
    return True


def check_submission_capacity(actor, case):
    lock_capacity(CapacityLock.ANALYSIS)
    if not queue_has_capacity(actor, case) or not reserve(
        "analysis-submissions", actor.pk, limit=500, window=timedelta(days=1)
    ):
        raise AnalysisError("analysis_capacity")


def check_batch_submissions(actor, case):
    lock_capacity(CapacityLock.ANALYSIS)
    pending = CaseAnalysisBatch.objects.filter(status="queued").order_by()
    if any(
        batches.values("pk")[:limit].count() >= limit
        for batches, limit in (
            (pending.filter(requested_by=actor), 16),
            (pending.filter(case=case), 24),
            (pending, 128),
        )
    ) or not reserve(
        "analysis-batch-submissions", actor.pk, limit=100, window=timedelta(days=1)
    ):
        raise ValidationError(error_message("analysis_capacity"))


def reserve_inference(
    actor_id, case_id, request_bytes, *, recording_transcription=False
):
    window = timedelta(days=1)
    mib = 1024 * 1024
    budgets = [("installation", "all", 5000, 1024 * mib)]
    if not recording_transcription:
        budgets.extend(
            [("account", actor_id, 256, 64 * mib), ("case", case_id, 512, 128 * mib)]
        )
    for dimension, subject, attempts, byte_limit in budgets:
        if not reserve(
            f"inference-{dimension}-attempts", subject, limit=attempts, window=window
        ) or not reserve(
            f"inference-{dimension}-bytes",
            subject,
            amount=request_bytes,
            limit=byte_limit,
            window=window,
        ):
            raise AnalysisError("gateway_usage_limit")
