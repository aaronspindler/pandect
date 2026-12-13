"""Submit or resume a case batch and record delivery in the same transaction."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404

from cases.permissions import get_case, require_verified_email
from core.analysis.capacity import check_batch_submissions
from core.analysis.import_checks import imported_sources
from core.models import CaseAnalysisBatch


@transaction.atomic
def resume_case_analysis(actor, case_id, batch_id):
    """Resume a stopped preparation after its last committed page."""
    case = get_case(actor, case_id, edit=True, lock=True)
    batch = (
        CaseAnalysisBatch.objects.select_for_update()
        .filter(
            pk=batch_id,
            case=case,
            requested_by=actor,
            scope__analysis_version=2,
        )
        .first()
    )
    if batch is None:
        raise Http404("Analysis batch unavailable.")
    require_verified_email(actor)
    if batch.status != CaseAnalysisBatch.Status.FAILED:
        return batch, False
    batch.status = CaseAnalysisBatch.Status.QUEUED
    batch.error_code = ""
    batch.save(update_fields=("status", "error_code"))
    from core.analysis.tasks import prepare_case_analysis

    prepare_case_analysis.enqueue(str(batch.pk))
    if batch.scope.get("type") == "message_leads":
        from phone.message_lead_jobs import monitor_message_lead_batch

        monitor_message_lead_batch(batch.pk)
    return batch, True


@transaction.atomic
def start_case_analysis(actor, case_id, *, submission_id, scope, automatic=False):
    case = get_case(actor, case_id, edit=True, lock=True)
    if not scope:
        raise ValidationError("Choose an analysis scope.")
    if scope.get("type") not in {
        "added",
        "call-history",
        "reprocess",
        "instance_summaries",
        "search_generation",
        "failed_retries",
        "conversation_grouping",
    }:
        if not imported_sources(case, scope)[1].exists():
            raise ValidationError("This import has no newly added evidence to check.")
    existing = CaseAnalysisBatch.objects.filter(
        case=case, requested_by=actor, submission_id=submission_id
    ).first()
    if existing:
        if existing.scope != scope:
            raise ValidationError(
                "This submission was already used for another analysis."
            )
        return existing, False
    try:
        with transaction.atomic():
            if not automatic:
                check_batch_submissions(actor, case)
            batch = CaseAnalysisBatch.objects.create(
                submission_id=submission_id, case=case, requested_by=actor, scope=scope
            )
    except IntegrityError:
        raise ValidationError(
            "This submission was already used for another analysis."
        ) from None
    from core.analysis.tasks import prepare_case_analysis

    prepare_case_analysis.enqueue(str(batch.pk))
    return batch, True
