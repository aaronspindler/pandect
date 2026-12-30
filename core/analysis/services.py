"""Submit and cancel case analysis runs under the current case lock."""

import json
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone

from cases.external import external_services_allowed
from cases.models import CaseActivity
from cases.permissions import get_case, get_case_for_verified_user
from core.analysis.capacity import check_submission_capacity
from core.analysis.errors import AnalysisError
from core.analysis.execution import (
    case_grant_revision,
    inference_configured,
    requires_inference,
    snapshot_execution,
    validate_case_execution_grant,
)
from core.analysis.operations import PAIR_MESSAGE_OPERATIONS, get_operation
from core.analysis.source_limits import check_operation_source_limits
from core.analysis.source_resolution import (
    REVIEW_CHECKS,
    SourceResolutionCache,
    pin_extractions,
    resolve_processing_inputs,
    resolve_snapshots,
)
from core.analysis.source_selection import selection_uuid, snapshot_source_references
from core.analysis.transcripts import follow_up_transcription
from core.models import AnalysisRun
from core.tasks import ANALYSIS_QUEUE
from text.analysis.full_writing_search import OPERATION as FULL_WRITING_SEARCH
from text.analysis.writing_runs import freeze_writing_request, uses_writing_inventory

INHERIT_BATCH = object()
FINISHED = set(AnalysisRun.Status.values) - {"queued", "running"}


def case_run(case, run_id):
    try:
        return (
            AnalysisRun.objects.select_related("requested_by", "previous_run")
            .filter(Q(previous_run__isnull=True) | Q(previous_run__case=case))
            .get(case=case, pk=run_id)
        )
    except AnalysisRun.DoesNotExist:
        raise Http404("Processing not found.") from None


def _parameter_limit(operation, parameters):
    if uses_writing_inventory(operation, parameters):
        return 1_048_576
    return 65_536 if operation == "question_synthesis" else 32_768


def _validate_settings(parameters, limit):
    try:
        if (
            isinstance(parameters, dict)
            and len(json.dumps(parameters, allow_nan=False).encode()) <= limit
        ):
            return
    except ValueError, TypeError:
        pass
    raise ValidationError("Analysis settings exceed the supported limit.")


def _requested_settings(parameters):
    """Execution and approval are always derived from trusted case settings."""
    return {
        k: v
        for k, v in parameters.items()
        if k not in {"_execution", "_external_approval"}
    }


def _approved_execution(
    case, operation, parameters, approved_execution, external_grant_revision
):
    execution = snapshot_execution(operation, parameters, case=case)
    external = bool(execution and execution["location"] == "external")
    if approved_execution is not None and approved_execution != execution:
        raise AnalysisError("execution_changed")
    if external:
        if not external_services_allowed(case):
            raise AnalysisError("external_processing_disabled")
        if requires_inference(operation, parameters) and not inference_configured(
            execution
        ):
            code = (
                "gateway_transcription_not_configured"
                if operation == "transcription"
                else "gateway_not_configured"
            )
            raise AnalysisError(code)
        if external_grant_revision is None:
            external_grant_revision = case_grant_revision(case, operation, execution)
        validate_case_execution_grant(
            case, operation, execution, external_grant_revision
        )
    return execution, external_grant_revision


def _lock_after_inventory(actor, case_id, revision):
    case = get_case_for_verified_user(actor.pk, case_id, edit=True, lock=True)
    current = (
        CaseActivity.objects.select_for_update()
        .values_list("evidence", "people")
        .get(case=case)
    )
    if current != revision:
        raise ValidationError("The case changed while selecting writing. Try again.")
    return case


def _validate_resubmission(existing, requested):
    def comparable(values):
        return [{k: v for k, v in x.items() if k != "id"} for x in values]

    if (
        existing.operation != requested.operation
        or _requested_settings(existing.parameters) != requested.parameters
        or comparable(existing.inputs) != comparable(requested.inputs)
        or existing.external_processing != requested.external_processing
        or existing.previous_run_id != requested.previous_run_id
        or existing.batch_id != requested.batch_id
    ):
        raise ValidationError(
            "This submission was already used for different analysis settings."
        )


@transaction.atomic
def start_run(
    actor,
    case_id,
    operation,
    selections,
    *,
    parameters=None,
    submission_id=None,
    previous_run=None,
    batch=INHERIT_BATCH,
    approved_execution=None,
    external_grant_revision=None,
    require_retained_inputs=False,
    reuse_published_extraction=False,
    prepared=False,
    source_cache=None,
):
    # A full writer search reads the case-wide inventory before serializing
    # with other editors. It is local and has no side effects during selection.
    case = get_case(actor, case_id, edit=True, lock=operation != FULL_WRITING_SEARCH)
    if previous_run and previous_run.case_id != case.pk:
        raise Http404("Processing not found.")
    if batch is INHERIT_BATCH:
        batch = previous_run.batch if previous_run else None
    if batch and (
        batch.case_id != case.pk
        or (
            batch.requested_by_id != actor.pk
            and not (previous_run and previous_run.batch_id == batch.pk)
        )
    ):
        raise ValidationError("Choose an analysis batch requested by you in this case.")
    # This cache belongs to one preparation step under the current case lock.
    # Recheck permissions and fresh source references before using its bodies.
    cache = source_cache.for_prepared_run() if source_cache is not None else None
    specification = get_operation(operation)
    parameters = {} if parameters is None else parameters
    parameter_limit = _parameter_limit(operation, parameters)
    _validate_settings(parameters, parameter_limit)
    parameters = _requested_settings(parameters)
    execution, external_grant_revision = _approved_execution(
        case, operation, parameters, approved_execution, external_grant_revision
    )
    external = bool(execution and execution["location"] == "external")
    if operation in {
        "image_similarity",
        "native_text",
        "email_attachments",
        "travel_history",
        "email_references",
        "exhibit_inventory",
    }:
        require_retained_inputs = True
    if operation == "native_text" and any(
        s.get("result_id")
        or s.get("attachment_id")
        or s.get("geocode_candidate") is not None
        for s in selections
    ):
        raise ValidationError("Choose original documents to extract text.")
    if operation == "claim_comparison":
        from text.analysis.claim_comparison import MAX_SOURCES, validate_selection

        if not 2 <= len(selections) <= MAX_SOURCES:
            raise ValidationError(
                "Select one claim source and one to five other sources."
            )
    submission_id = UUID(selection_uuid(submission_id or uuid4()))
    submissions = AnalysisRun.objects.filter(
        case=case, requested_by=actor, submission_id=submission_id
    )
    existing = submissions.first()
    revision = (
        (case.activity.evidence, case.activity.people)
        if operation == FULL_WRITING_SEARCH
        else None
    )
    writing = freeze_writing_request(
        case, operation, parameters, selections, previous_run, existing
    )
    if writing:
        parameters, snapshots = writing
        if revision is not None:
            case = _lock_after_inventory(actor, case_id, revision)
            # A matching submission may have committed while we read the inventory.
            existing = submissions.first()
    else:
        check_operation_source_limits(case, operation, parameters, selections)
        if operation == "bagit_receipt":
            (delivery,) = selections
            selections = [delivery | {"id": selection_uuid(delivery["id"])}]
        snapshots = snapshot_source_references(
            case,
            selections,
            allowed_kinds=specification.kinds,
            direct_messages=operation in PAIR_MESSAGE_OPERATIONS,
        )
        if operation == "event_notices":
            from socialmedia.event_notices import notice_capture

            for snapshot in snapshots:
                times = notice_capture(case, snapshot["evidence_id"])
                if times is None:
                    raise ValidationError("Choose two public post excerpts.")
                snapshot["notice_capture"] = times
            require_retained_inputs = True
        if operation == "recording_comparison":
            pin_extractions(case, snapshots, "transcript_sha256")
            require_retained_inputs = True
        if operation == "source_dependence":
            pin_extractions(case, snapshots, "extraction_sha256")
    expected = snapshots
    if (
        operation == "source_dependence"
        and previous_run
        and previous_run.method_version == "1"
    ):
        # Earlier runs pinned the extraction ID and original but had no item digest.
        expected = [
            {k: v for k, v in entry.items() if k != "extraction_sha256"}
            for entry in snapshots
        ]
    if (
        previous_run
        and (
            writing
            or require_retained_inputs
            or operation
            in {
                "claim_comparison",
                "droid_report",
                "journey_claims",
                "bagit_receipt",
                "sighting_group",
                "source_dependence",
            }
        )
        and (previous_run.operation != operation or previous_run.inputs != expected)
    ):
        raise AnalysisError("source_changed")
    if operation in REVIEW_CHECKS and previous_run and prepared:
        # A failed-checks page holds the case lock. Verify active snapshots
        # here and let each worker read its files outside the transaction.
        cache = SourceResolutionCache(case, active_only=True, check_files=False)
    run = AnalysisRun(
        case=case,
        requested_by=actor,
        operation=operation,
        method_version=specification.version,
        parameters=parameters,
        inputs=snapshots,
        submission_id=submission_id,
        external_processing=external,
        previous_run=previous_run,
        batch=batch,
    )
    if existing:
        _validate_resubmission(existing, run)
        if not writing:
            if (
                parameters.get("_search_generation") == "briefs"
                and operation == "text_topics"
            ):
                resolve_processing_inputs(existing, case)
            else:
                resolve_snapshots(
                    snapshots,
                    case,
                    cache=cache or SourceResolutionCache(case, active_only=True),
                )
        return existing, False
    if execution is not None:
        run.parameters = parameters | {"_execution": execution}
    if external:
        run.parameters["_external_approval"] = {"revision": external_grant_revision}
    _validate_settings(run.parameters, parameter_limit)
    if not writing:
        resolved = resolve_processing_inputs(
            run, case, material_checked=True, cache=cache
        )
        from .extraction_reuse import reuse_run

        if reused := reuse_run(run, resolved, published=reuse_published_extraction):
            return reused, False
        if operation == "claim_comparison":
            validate_selection(resolved, run.parameters)
        elif operation == "source_dependence":
            from core.analysis.source_dependence import (
                validate_selection as validate_originals,
            )

            validate_originals(resolved)
        elif operation == "question_synthesis":
            from text.analysis.synthesis import records_for_selection

            records_for_selection(resolved, run.parameters)
    try:
        with transaction.atomic():
            if not prepared:
                check_submission_capacity(actor, case)
            run.save()
    except IntegrityError:
        if submissions.exists():
            raise ValidationError(
                "This submission was already used for different analysis settings."
            ) from None
        raise
    from core.analysis.tasks import process_analysis

    if execution is not None:
        process_analysis = process_analysis.using(queue_name=ANALYSIS_QUEUE)
    process_analysis.enqueue(str(run.pk))
    return run, True


@transaction.atomic
def cancel_run(actor, case_id, run_id):
    case = get_case(actor, case_id, edit=True, lock=True)
    run = AnalysisRun.objects.select_for_update().filter(case=case, pk=run_id).first()
    if run is None:
        raise Http404("Processing not found.")
    if run.status not in FINISHED:
        run.status = "cancelled"
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "finished_at"])
        follow_up_transcription(run)
        if run.operation == "native_text":
            from core.evidence_chat.proposals import run_finished

            run_finished(run)
    return run
