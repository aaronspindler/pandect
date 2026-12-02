"""Small application maintenance and worker diagnostics."""

from django.utils import timezone

from core.task_delivery import task

ANALYSIS_QUEUE = "analysis"


@task
def worker_probe(nonce):
    """Return a synthetic nonce so an operator can verify worker execution."""
    return nonce


@task(log_target=("DeletionReview", "review_id"))
def expire_deletion_review(review_id):
    from core.models import DeletionReview

    DeletionReview.objects.filter(pk=review_id, expires_at__lte=timezone.now()).delete()
