"""Current action and failure predicates shared by Case overview and Processing."""

from django.db.models import Exists, OuterRef, Q, TextField
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast

from core.analysis.operations import OPERATIONS
from core.case_search.indexing import search_index_state
from core.evidence.queries import scoped_evidence
from core.evidence_chat.processing import case_turns, current_chat_failure
from core.models import AnalysisRun, CaseAnalysisBatch
from geo.address_assessments import current_address_assessments
from geo.processing import (
    ADDRESS_FAILURE,
    ADDRESS_REVIEW,
    FAILED_TRIPS,
    VEHICLE_FAILURE,
    VEHICLE_REVIEW,
    case_imports,
    case_trip_generations,
    current_trip,
)
from phone.processing import CALL_FAILURE, CALL_REVIEW, case_call_imports, current_daily
from phone.screenshot_imports import pending_screenshot_reviews
from socialmedia.processing import case_scans


def pending_message_reviews(case, all_runs, *, can_edit):
    followups = AnalysisRun.objects.filter(case=case, previous_run=OuterRef("pk"))
    active_documents = (
        scoped_evidence(case, "document")
        .filter(is_archived=False)
        .annotate(document_key=Cast("pk", TextField()))
        .values("document_key")
    )
    ready_messages = (
        all_runs.filter(
            operation="imessage_import",
            method_version=OPERATIONS["imessage_import"].version,
            parameters__contains={"phase": "preview"},
            status__in=("complete", "partial"),
            result__case=case,
            result__data__metrics__ready_rows__gt=0,
        )
        .alias(document_key=KeyTextTransform.from_lookup("inputs__0__evidence_id"))
        .filter(~Exists(followups), document_key__in=active_documents)
    )
    if can_edit:
        ready_messages = all_runs.filter(
            Q(pk__in=ready_messages.values("pk"))
            | Q(pk__in=pending_screenshot_reviews(case))
        )
    return ready_messages


def current_failed_batches(all_batches):
    newer_batches = all_batches.filter(
        Q(created_at__gt=OuterRef("created_at"))
        | Q(created_at=OuterRef("created_at"), pk__lt=OuterRef("pk"))
    ).filter(
        Q(scope=OuterRef("scope"))
        | Q(
            Q(scope__type="reprocess"),
            scope__type=OuterRef("scope__type"),
            scope__kinds=OuterRef("scope__kinds"),
        )
        & (
            Q(scope__mode=OuterRef("scope__mode"))
            | Q(scope__analysis_version=OuterRef("scope__analysis_version"))
        )
        | Q(
            scope__type__in=("messages", "vehicle"),
            scope__type=OuterRef("scope__type"),
            scope__id=OuterRef("scope__id"),
        )
        | Q(
            Q(scope__type="instance_summaries"),
            scope__type=OuterRef("scope__type"),
            scope__people=OuterRef("scope__people"),
            scope__instances=OuterRef("scope__instances"),
        )
        | Q(
            scope__type__in=("failed_retries", "message_leads"),
            scope__type__exact=OuterRef("scope__type"),
        )
    )
    return all_batches.filter(status="failed").filter(~Exists(newer_batches))


def current_failed_runs(runs):
    return runs.filter(status="failed", failure_acknowledged_at__isnull=True).filter(
        ~Exists(runs.filter(previous_run=OuterRef("pk")))
    )


def has_failed_work(case):
    """Link editors to current failures even when no check can be retried in bulk."""
    return (
        type(case)
        .objects.filter(
            Exists(current_failed_runs(AnalysisRun.objects.filter(case=case)))
            | Exists(
                current_failed_batches(CaseAnalysisBatch.objects.filter(case=case))
            )
            | Exists(case_turns(case).filter(current_chat_failure(case)))
            | Exists(case_imports(case).filter(VEHICLE_FAILURE))
            | Exists(case_call_imports(case).filter(CALL_FAILURE))
            | Exists(
                case_trip_generations(case).filter(FAILED_TRIPS, current_trip(case))
            )
            | Exists(current_address_assessments(case).filter(ADDRESS_FAILURE))
            | Exists(current_daily(case).filter(status="failed"))
            | Exists(case_scans(case).filter(effective_status="failed")),
            pk=case.pk,
        )
        .exists()
        or search_index_state(case)[1] == "failed"
    )


def has_pending_reviews(case):
    """Show the same review destinations on Case overview and Processing."""
    messages = pending_message_reviews(
        case, AnalysisRun.objects.filter(case=case), can_edit=True
    )
    return (
        type(case)
        .objects.filter(
            Exists(messages)
            | Exists(case_imports(case).filter(VEHICLE_REVIEW))
            | Exists(case_call_imports(case).filter(CALL_REVIEW))
            | Exists(current_address_assessments(case).filter(ADDRESS_REVIEW)),
            pk=case.pk,
        )
        .exists()
    )
