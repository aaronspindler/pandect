"""Execute authorized analysis and atomically publish results and follow-ups."""

import hashlib
import logging
from itertools import batched

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from cases.models import Case, CaseActivity
from cases.permissions import get_case, require_verified_email
from core.analysis.artifacts import (
    MAX_PREVIEW_TOTAL_BYTES,
    MAX_REFERENCE_TOTAL_BYTES,
    decode_artifact,
)
from core.analysis.diagnostics import log_analysis_failure, model_validation_code
from core.analysis.errors import AnalysisError
from core.analysis.execution import (
    requires_inference,
    validate_case_execution_grant,
    validate_execution,
)
from core.analysis.operations import (
    OPERATIONS,
    SCREENSHOT_MESSAGES,
    TRANSCRIPTION_COMPARISON,
    get_operation,
)
from core.analysis.published import PASSAGE_OPERATIONS
from core.analysis.result_validation import validate_output
from core.analysis.services import FINISHED
from core.analysis.source_resolution import (
    REVIEW_CHECKS,
    resolve_processing_inputs,
    resolve_review_inputs,
)
from core.analysis.transcripts import follow_up_transcription, transcript_group
from core.models import AnalysisArtifact, AnalysisResult, AnalysisRun, ExtractedPassage
from document.analysis import references
from geo.analysis.external.geocoding import GeocodingError
from text.analysis.attributed_sources import verify_membership, writing_scope
from text.analysis.writing_runs import WRITING_SEARCHES, analyze_writing

logger = logging.getLogger("core.background.analysis")


def _log_run_state(run, stage, status):
    logger.info(
        "Analysis run event=state_changed target=AnalysisRun/%s case_id=%s "
        "operation=%s stage=%s status=%s attempt=%s",
        run.pk,
        run.case_id,
        run.operation if run.operation in OPERATIONS else "unknown",
        stage,
        status,
        run.attempts,
    )


def _authorize_run(run, *, lock=False):
    actor = get_user_model().objects.get(pk=run.requested_by_id)
    case = get_case(actor, run.case_id, edit=True, lock=lock)
    require_verified_email(actor, "Verify your email before processing.")
    if run.parameters.get("_search_generation"):
        raise AnalysisError("execution_changed")
    status = AnalysisRun.objects.values_list("status", flat=True).get(pk=run.pk)
    if status in FINISHED:
        raise AnalysisError("processing_cancelled")
    return case


def _authorize_execution(run, case):
    execution = validate_execution(run, case)
    if run.external_processing:
        if (
            run.operation == "message_leads"
            and not case.automatic_message_leads_enabled
            and run.batch_id
            and run.batch.scope.get("type") == "message_leads"
        ):
            raise AnalysisError("automatic_message_leads_disabled")
        validate_case_execution_grant(
            case,
            run.operation,
            execution,
            run.parameters.get("_external_approval", {}).get("revision"),
        )
    return execution


def authorize_run(run, *, lock=False, check_sources=True):
    case = _authorize_run(run, lock=lock)
    _authorize_execution(run, case)
    if check_sources:
        if scope := writing_scope(run.operation, run.parameters):
            verify_membership(case, scope, run.inputs)
        elif lock and run.operation in REVIEW_CHECKS:
            resolve_review_inputs(run, case)
        else:
            resolve_processing_inputs(run, case)
    return case


def _extracted_passages(result, sources):
    sources_by_id = {str(source.id): source for source in sources}
    for item_index, item in enumerate(result.data.get("items", [])):
        if not item.get("text"):
            continue
        for ref in item["source_ids"]:
            source = sources_by_id[ref]
            yield ExtractedPassage(
                case_id=result.case_id,
                result=result,
                kind=source.kind,
                evidence_id=source.item.pk,
                evidence_sha256=source.item.sha256,
                attachment_id=source.attachment.pk if source.attachment else None,
                text=item["text"],
                item_index=item_index,
                anchors=item.get("anchors", []),
            )


def _prepare_operation(run, case, writing):
    try:
        operation = get_operation(run.operation)
    except ValidationError as error:
        raise AnalysisError("processing_version_unavailable") from error
    if operation.version != run.method_version:
        raise AnalysisError("processing_version_unavailable")
    from core.analysis.gateway import GatewayClient

    execution = _authorize_execution(run, case)

    def authorize(**kw):
        return authorize_run(run, **kw)

    purpose = requires_inference(run.operation, run.parameters)
    client = GatewayClient(run, authorize)
    kwargs = {}
    if operation.inference in {"transcription", "vision"}:
        kwargs["client"] = client
    if operation.authorize_worker or operation.geographic:
        kwargs["authorize"] = authorize
    if purpose == "text":
        kwargs["infer"] = client.infer
    if run.operation == "event_notices":
        kwargs["times"] = [entry["notice_capture"] for entry in run.inputs]
    if run.operation == "style_change" and not writing:
        kwargs["case"] = case
    parameters = dict(run.parameters)
    if operation.geographic:
        parameters["external_processing"] = run.external_processing
    return operation, execution, parameters, kwargs


def _validated_output(run, parameters, data, sources, source_lengths):
    if not isinstance(data, dict):
        raise AnalysisError("invalid_result")
    if "_import_analysis" in parameters:
        from phone.analysis.ingest import describe_import_selection

        describe_import_selection(data, run)
    if "_reprocessing" in parameters:
        from core.analysis.reprocessing import describe_reprocessing_selection

        describe_reprocessing_selection(data, run)
    if "_comparison" in parameters:
        from core.analysis.history import describe_anchored_comparison

        describe_anchored_comparison(data, run)
    artifacts = data.pop("artifacts", [])
    if not isinstance(artifacts, list) or len(artifacts) > 500:
        raise AnalysisError("invalid_preview")
    data = validate_output(
        data, sources, operation=run.operation, source_lengths=source_lengths
    )
    return data, artifacts


def _save_artifacts(result, artifacts, sources, originals):
    data = result.data
    totals = {kind: 0 for kind in AnalysisArtifact.Kind.values}
    reference_keys = set()
    prepared_findings = set()
    source_ids = {str(s.id) for s in sources}
    for payload in artifacts:
        raw, values = decode_artifact(payload, source_ids)
        kind = values["kind"]
        finding_index = values.get("metadata", {}).get("finding_index")
        if finding_index is not None:
            if (
                finding_index >= len(data.get("items", []))
                or values["source_id"] not in data["items"][finding_index]["source_ids"]
                or finding_index in prepared_findings
            ):
                raise AnalysisError("invalid_artifact")
            prepared_findings.add(finding_index)
        totals[kind] += len(raw)
        reference = kind == AnalysisArtifact.Kind.GEOGRAPHIC_REFERENCE
        limit = MAX_REFERENCE_TOTAL_BYTES if reference else MAX_PREVIEW_TOTAL_BYTES
        if totals[kind] > limit:
            raise AnalysisError("invalid_artifact")
        if reference:
            key = values["metadata"]["reference_key"]
            if key in reference_keys:
                raise AnalysisError("invalid_artifact")
            reference_keys.add(key)
        artifact = AnalysisArtifact(
            case=result.case,
            result=result,
            sha256=hashlib.sha256(raw).hexdigest(),
            **values,
        )
        filename = "reference.json" if reference else "preview.jpg"
        artifact.file.save(filename, ContentFile(raw), save=False)
        originals.append(artifact.file)
        artifact.save()


def _schedule_followups(run, current, result):
    from core.case_search.indexing import result_published

    result_published(result)
    if run.operation == "geocode_locations":
        from geo.address_assessments import queue_lookup_assessment

        queue_lookup_assessment(result, run.requested_by_id)
    if not follow_up_transcription(run) and run.parameters.get("automatic_followup"):
        from core.analysis.automatic import follow_up_extraction

        follow_up_extraction(run, result)
    if run.operation == "imessage_import" and run.parameters.get("phase") == "import":
        from phone.analysis.ingest import start_import_analysis

        start_import_analysis(run, result.data)
    if run.operation == "native_text":
        from core.analysis.extraction_reuse import follow_reused_extractions
        from core.evidence_chat.proposals import run_finished

        follow_reused_extractions(run, result)
        run_finished(current)


def _publish_result(
    run,
    sources,
    data,
    artifacts,
    *,
    execution,
    writing,
    import_rows,
    import_source_marker,
):
    if writing:
        case = _authorize_run(run)
        activity = CaseActivity.objects.filter(case_id=run.case_id)
        writing_revision = activity.values_list("evidence", "people").get()
        verify_membership(case, writing, run.inputs)
    from core.storage import retain_uploaded_originals

    if run.operation == "native_text":
        from document.analysis.transactions import verify_order_originals

        verify_order_originals(sources, data)
    if run.operation in REVIEW_CHECKS:
        # Check slow storage before locking. Reload the actor and active snapshots
        # under the lock so a concurrent revocation prevents publication.
        _authorize_run(run)
        REVIEW_CHECKS[run.operation](sources)
    with retain_uploaded_originals() as originals:
        case = authorize_run(run, lock=True, check_sources=not writing)
        current = AnalysisRun.objects.select_for_update().get(pk=run.pk)
        if current.status != "running":
            return current.status
        if writing:
            # Every evidence write advances this row in the same transaction.
            # Lock it only for publication, after the streaming byte checks.
            current_revision = (
                activity.select_for_update().values_list("evidence", "people").get()
            )
            if current_revision != writing_revision:
                # Author identification can change when a person is added.
                # Verify the selection again under the revision lock.
                verify_membership(case, writing, run.inputs)
        if (
            run.operation == "imessage_import"
            and run.parameters.get("phase") == "import"
        ):
            from phone.message_import_publication import apply_import

            apply_import(
                run,
                data,
                sources,
                publication=import_rows,
                source_marker=import_source_marker,
                originals=originals,
            )
            # Publication adds exact message membership; it shares the result bound.
            data = validate_output(data, sources)
        result = AnalysisResult.objects.create(
            case=case,
            run=run,
            data=data,
            provenance={
                "method_version": run.method_version,
                "operation": run.operation,
                "external_processing": run.external_processing,
                "source_inputs": run.inputs,
                **(
                    {"reported_source": sources[0].item.source}
                    if run.operation == "bagit_receipt"
                    else {}
                ),
                **({"execution": execution} if execution is not None else {}),
                **(
                    {
                        "external_services_revision": run.parameters[
                            "_external_approval"
                        ]["revision"]
                    }
                    if run.external_processing
                    else {}
                ),
            },
        )
        from core.analysis.catalogue import project_result

        project_result(result)
        if run.operation == "narrative_relationships":
            from core.relationships import publish_relationships

            publish_relationships(result, sources)
        _save_artifacts(result, artifacts, sources, originals)
        if run.operation in PASSAGE_OPERATIONS:
            for batch in batched(
                _extracted_passages(result, sources), 500, strict=False
            ):
                ExtractedPassage.objects.bulk_create(batch)
        current.status = data.get("outcome", "complete")
        current.progress = 100
        current.finished_at = timezone.now()
        current.save(update_fields=["status", "progress", "finished_at"])
        _schedule_followups(run, current, result)
    _log_run_state(run, AnalysisRun.Stage.PUBLICATION, current.status)
    return str(result.pk)


def _fail_run(run, code, stage):
    with transaction.atomic():
        if transcript_group(run) or run.operation == "native_text":
            Case.objects.select_for_update().filter(pk=run.case_id).first()
        failed = AnalysisRun.objects.filter(pk=run.pk, status="running").update(
            status="failed", error_code=code, finished_at=timezone.now()
        )
        if failed:
            from core.analysis.published import PASSAGE_OPERATIONS
            from core.case_search.lifecycle import recheck_reply_notes

            if run.operation in PASSAGE_OPERATIONS:
                recheck_reply_notes(run.case_id)
            follow_up_transcription(run)
            if run.operation == "native_text":
                from core.evidence_chat.proposals import run_finished

                run.refresh_from_db(fields=["status", "error_code"])
                run_finished(run)
    if failed:
        _log_run_state(run, stage, AnalysisRun.Status.FAILED)
    return code


def process_run(run_id):
    with transaction.atomic():
        try:
            run = AnalysisRun.objects.select_for_update().get(pk=run_id)
        except AnalysisRun.DoesNotExist:
            return "unavailable"
        if run.status != "queued":
            return run.status
        run.status = "running"
        run.attempts += 1
        run.started_at = timezone.now()
        run.stage = AnalysisRun.Stage.SOURCES
        run.save(update_fields=["status", "attempts", "started_at", "stage"])
    _log_run_state(run, AnalysisRun.Stage.SOURCES, AnalysisRun.Status.RUNNING)
    import_rows = import_source_marker = None
    stage = "authorization"
    try:
        case = _authorize_run(run)
        writing = writing_scope(run.operation, run.parameters)
        sources = [] if writing else resolve_processing_inputs(run, case)
        operation, execution, parameters, kwargs = _prepare_operation(
            run, case, writing
        )
        stage = "analysis"
        running = AnalysisRun.objects.filter(
            pk=run.pk, status=AnalysisRun.Status.RUNNING
        )
        if not running.update(stage=AnalysisRun.Stage.ANALYSIS):
            raise AnalysisError("processing_cancelled")
        _log_run_state(run, AnalysisRun.Stage.ANALYSIS, AnalysisRun.Status.RUNNING)

        def report_progress(progress):
            _authorize_run(run)
            if progress > run.progress:
                running.update(progress=progress)
                run.progress = progress

        source_lengths = None
        if writing or run.operation in WRITING_SEARCHES:
            data, source_lengths = analyze_writing(
                run, case, writing, operation, report_progress
            )
        elif run.operation == "imessage_import" and parameters.get("phase") == "import":
            from phone.message_import_publication import stage_import

            data, import_rows, import_source_marker = stage_import(sources, parameters)
        else:
            if run.operation in {
                TRANSCRIPTION_COMPARISON,
                *references.OPERATIONS,
                "email_attachments",
                "droid_report",
                "travel_history",
            }:
                kwargs["report_progress"] = report_progress
            if run.operation == SCREENSHOT_MESSAGES:
                from phone.screenshot_imports import published_screenshot_images

                kwargs["report_progress"] = report_progress
                kwargs["reviewed_images"] = published_screenshot_images(run)
            data = operation.function(sources, parameters, **kwargs)
        stage = "validation"
        data, artifacts = _validated_output(
            run, parameters, data, sources, source_lengths
        )
        stage = "publication"
        if not running.update(stage=AnalysisRun.Stage.PUBLICATION):
            raise AnalysisError("processing_cancelled")
        _log_run_state(run, AnalysisRun.Stage.PUBLICATION, AnalysisRun.Status.RUNNING)
        return _publish_result(
            run,
            sources,
            data,
            artifacts,
            execution=execution,
            writing=writing,
            import_rows=import_rows,
            import_source_marker=import_source_marker,
        )
    except (PermissionDenied, Http404) as error:
        code = "access_removed"
        log_analysis_failure(run, error, code, stage)
    except (AnalysisError, GeocodingError) as error:
        code = error.code
        log_analysis_failure(run, error, code, stage)
    except Exception as error:
        # Parser/provider strings can contain private source contents.
        code = model_validation_code(error) or "processing_failed"
        log_analysis_failure(run, error, code, stage)
    finally:
        if import_rows is not None:
            import_rows.close()
    return _fail_run(run, code, stage)
