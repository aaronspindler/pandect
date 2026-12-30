"""Queue new attempts for retained processing checks."""

from uuid import UUID, uuid4, uuid5

from django.contrib.postgres.aggregates import BoolOr
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.utils import timezone

from cases.external import external_services_allowed
from cases.permissions import get_case, get_case_for_verified_user
from core.analysis.approval import (
    TransferReviewRequired,
    require_transfer_review,
    transfer_confirmation,
    transfer_details,
)
from core.analysis.batch_progress import preparation_error_code
from core.analysis.batch_submission import start_case_analysis
from core.analysis.errors import AnalysisError, error_message
from core.analysis.execution import (
    available_executions,
    batch_grant_revision,
    case_execution_grant,
    case_grant_revision,
    configured_external_executions,
    requires_inference,
)
from core.analysis.history import wording_search_revision
from core.analysis.manual import start_available_run
from core.analysis.operations import OPERATIONS, TRANSCRIPTION_COMPARISON
from core.analysis.services import case_run
from core.analysis.source_resolution import (
    REVIEW_CHECKS,
    SourceResolutionCache,
    resolve_active_inputs,
    resolve_review_inputs,
    verified_reference_sources,
)
from core.evidence.types import CALL_KINDS
from core.models import AnalysisResult, AnalysisRun, CaseAnalysisBatch

RETRIES_PER_STEP = 10
EXTRACTIONS = ("native_text", "ocr", "transcription")
TEXT_FOLLOWUPS = (
    "text_topics",
    "content_events",
    "narrative_relationships",
    "conversation_link",
)


def retry_route(case, run):
    if run.operation == TRANSCRIPTION_COMPARISON:
        raise AnalysisError("transcription_review_required")
    parameters = run.parameters
    if requires_inference(run.operation, parameters):
        if "backend" not in parameters and run.external_processing:
            parameters = parameters | {"backend": "gateway"}
        backend = parameters.get("backend", "local")
    else:
        backend = "external" if run.external_processing else "local"
    available = available_executions(case, run.operation, parameters)
    if backend not in available:
        raise AnalysisError("original_route_unavailable")
    return parameters, available[backend]


def _extraction_routes(case, runs, available):
    """Check retained follow-ups without loading every failed run or its inputs."""
    runs = runs.filter(
        Q(parameters__automatic_followup=True)
        | Q(operation="transcription", parameters__has_key="_transcript_group"),
        operation__in=EXTRACTIONS,
        batch__case=case,
        batch__scope__type__in=("added", "reprocess"),
    )
    revision = str(case.external_ai_revision)
    checks = {}
    for op in TEXT_FOLLOWUPS:
        if op not in available:
            continue
        approved = Q(**{f"batch__scope__external_grants__{op}": revision}) | Q(
            ~Q(batch__scope__has_key="external_grants"),
            batch__scope__external_grant_revision=revision,
        )
        matches = Q(**{f"batch__scope__executions__{op}:gateway": available[op]})
        if op == "conversation_link":
            matches &= Q(inputs__0__kind__in=CALL_KINDS)
        checks[op] = BoolOr(approved & matches)
    search = wording_search_revision(case)
    if search:
        checks["wording"] = BoolOr(
            Q(batch__scope__type="added", batch__scope__search_revision=search)
        )
    eligible = runs.aggregate(**checks)
    lookup = search if eligible.pop("wording", False) else ""
    return {op: available[op] for op, match in eligible.items() if match}, lookup


def retry_scope(case, *, run=None, route=None):
    """Only disclose destinations for this retry and its retained dependencies."""
    scope = {"executions": {}, "search_revision": ""}
    if run is None:
        runs = failed_checks(case)
        pending = set(
            runs.order_by().values_list("operation", "external_processing").distinct()
        )
        if not pending:
            return None
        if not external_services_allowed(case):
            return scope
        available = configured_external_executions(case)
        scope["executions"] = {
            op: execution
            for op, execution in available.items()
            if (op, True) in pending
        }
        if not any(op in EXTRACTIONS for op, _ in pending):
            return scope
        runs = runs.filter(Q(external_processing=False) | Q(operation__in=available))
    else:
        if route and route["location"] == "external":
            scope["executions"][run.operation] = route
        if (
            not run.batch_id
            or run.operation not in EXTRACTIONS
            or not external_services_allowed(case)
        ):
            return scope
        available = configured_external_executions(case)
        runs = AnalysisRun.objects.filter(case=case, pk=run.pk)
    followups, scope["search_revision"] = _extraction_routes(case, runs, available)
    scope["executions"].update(followups)
    return scope


def _reviewed_followups(retained, reviewed):
    """A service that returns after review must not expand this retry."""
    allowed = [
        op
        for op, route in reviewed.get("executions", {}).items()
        if op in TEXT_FOLLOWUPS
        and retained.get("executions", {}).get(f"{op}:gateway") == route
    ]
    search = reviewed.get("search_revision")
    if search and search == retained.get("search_revision"):
        allowed.append("wording_search")
    return allowed


def retry_confirmation(case, actor, scope, *, run_id=None):
    routes = scope["executions"]
    return transfer_confirmation(
        case,
        actor,
        ["retry", str(run_id), *routes],
        routes.values(),
        indexing=scope["search_revision"],
    )


def retry_notice(case, actor, scope, *, run_id=None):
    return {
        "retry_transfers": transfer_details(scope["executions"].values()),
        "retry_wording_search": bool(scope["search_revision"]),
        "retry_route_token": retry_confirmation(case, actor, scope, run_id=run_id),
    }


def retry_run(
    actor,
    case,
    prior,
    *,
    submission_id,
    require_retained_inputs=False,
    prepared=False,
    route_token=None,
    reviewed_scope=None,
    source_cache=None,
):
    batch_override = {}
    if prior.operation == "message_leads":
        from phone.message_lead_jobs import current_message_lead

        if covered := current_message_lead(case, prior):
            return covered, False
        if (
            not case.automatic_message_leads_enabled
            and prior.batch_id
            and prior.batch.scope.get("type") == "message_leads"
        ):
            batch_override["batch"] = None
    if prior.operation == "screenshot_messages":
        from phone.screenshot_imports import published_screenshot_review

        if published := published_screenshot_review(prior):
            return published, False
    choices = [
        {
            "kind": source["kind"],
            "id": source["evidence_id"],
            **{
                key: source[key]
                for key in ("attachment_id", "result_id", "geocode_candidate")
                if source.get(key) is not None
            },
        }
        for source in prior.inputs
    ]
    parameters, execution = retry_route(case, prior)
    if route_token is not None:  # Interactive retries, after any existing receipt.
        reviewed_scope = retry_scope(case, run=prior, route=execution)
        require_transfer_review(
            route_token,
            retry_confirmation(case, actor, reviewed_scope, run_id=prior.pk),
        )
    if (
        prior.operation in EXTRACTIONS
        and prior.batch_id
        and (
            parameters.get("automatic_followup") or parameters.get("_transcript_group")
        )
    ):
        if prior.batch.case_id != case.pk:
            raise Http404("Processing not found.")
        parameters = parameters | {
            "_retry_followups": _reviewed_followups(
                prior.batch.scope, reviewed_scope or {}
            )
        }
    if prior.operation == "message_leads" and prior.error_code == "source_archived":
        from phone.analysis.lead_candidates import select_message_lead_sources
        from phone.message_lead_jobs import active_message_lead_focus

        focus = active_message_lead_focus(case, prior).first()
        if focus is None:
            raise AnalysisError("source_archived")
        choices, parameters = select_message_lead_sources(case, focus)
        parameters["backend"] = "gateway"
        require_retained_inputs = False
    run, created = start_available_run(
        actor,
        case,
        prior.operation,
        choices,
        parameters,
        execution,
        previous_run=prior,
        submission_id=submission_id,
        require_retained_inputs=require_retained_inputs,
        prepared=prepared,
        source_cache=source_cache,
        **batch_override,
    )
    if created and prior.operation == "message_leads" and run.batch_id:
        from phone.message_lead_jobs import monitor_message_lead_batch

        monitor_message_lead_batch(run.batch_id)
    return run, created


def retry_analysis(actor, case_id, run_id, *, submission_id=None, route_token=""):
    """Return the run to display, whether a retry was queued, and any issue code."""
    case = get_case(actor, case_id, edit=True)
    prior = case_run(case, run_id)
    if prior.status in {AnalysisRun.Status.QUEUED, AnalysisRun.Status.RUNNING}:
        return prior, False, "prior_run_active"
    try:
        submission_id = UUID(str(submission_id)) if submission_id else uuid4()
        # An exact receipt is recoverable even if the original route changed.
        existing = AnalysisRun.objects.filter(
            submission_id=submission_id,
            case=case,
            requested_by=actor,
            previous_run=prior,
        ).first()
        if existing is not None:
            return existing, False, ""
        if prior.error_code == "order_review_limit":
            return prior, False, prior.error_code
        if prior.operation == "native_text":
            from document.analysis.transactions import (
                has_order_history,
                verify_order_originals,
            )

            saved = AnalysisResult.objects.filter(case=case, run=prior).first()
            if saved and has_order_history(saved.data.get("items", ())):
                # Charge even a failed read. Never hold budget or case locks over I/O.
                sources = resolve_active_inputs(
                    prior, case, require_current_review=False
                )
                verify_order_originals(sources, saved.data, actor_id=actor.pk)
        verified = ()
        if prior.operation in REVIEW_CHECKS:
            verified = resolve_review_inputs(prior, case)
            verified_reference_sources(actor.pk, prior, verified)
        with transaction.atomic():
            case = get_case_for_verified_user(actor.pk, case_id, edit=True, lock=True)
            cache = None
            if verified:
                cache = SourceResolutionCache(case, active_only=True)
                for source in verified:
                    cache.remember_verified_file(source.item)
            run, created = retry_run(
                actor,
                case,
                prior,
                submission_id=submission_id,
                route_token=route_token,
                source_cache=cache,
            )
    except TransferReviewRequired:
        return prior, False, "review_transfers"
    except ValueError, ValidationError:
        return prior, False, "source_unavailable"
    except AnalysisError as error:
        return prior, False, error.code
    return run, created, ""


@transaction.atomic
def acknowledge_failure(actor, case_id, run_id):
    case = get_case(actor, case_id, edit=True, lock=True)
    run = case_run(case, run_id)
    if run.status != AnalysisRun.Status.FAILED:
        raise Http404("Failed check not found.")
    if not run.failure_acknowledged_at:
        run.failure_acknowledged_at = timezone.now()
        run.failure_acknowledged_by = actor
        run.save(update_fields=("failure_acknowledged_at", "failure_acknowledged_by"))
    return run


def failed_checks(case):
    runs = AnalysisRun.objects.filter(case=case)
    return (
        runs.filter(
            status=AnalysisRun.Status.FAILED,
            operation__in=OPERATIONS,
            failure_acknowledged_at__isnull=True,
        )
        .exclude(operation=TRANSCRIPTION_COMPARISON)
        .exclude(error_code="order_review_limit")
        .filter(Q(previous_run__isnull=True) | Q(previous_run__case=case))
        .filter(Q(batch__isnull=True) | Q(batch__case=case))
        .filter(~Exists(runs.filter(previous_run=OuterRef("pk"))))
    )


def latest_failed_retry(case):
    return (
        CaseAnalysisBatch.objects.filter(case=case, scope__type="failed_retries")
        .only("status")
        .first()
    )


@transaction.atomic
def start_failed_retries(
    actor, case_id, *, submission_id, after_batch_id, route_token=""
):
    case = get_case(actor, case_id, edit=True, lock=True)
    existing = CaseAnalysisBatch.objects.filter(
        case=case, requested_by=actor, submission_id=submission_id
    ).first()
    if existing is not None:
        if existing.scope.get("type") != "failed_retries":
            raise ValidationError(
                "This submission was already used for another analysis."
            )
        return existing, False
    latest = latest_failed_retry(case)
    # A form predating a concurrent request returns that batch even after it finishes.
    if latest is not None and (
        latest.status == CaseAnalysisBatch.Status.QUEUED or latest.pk != after_batch_id
    ):
        return latest, False
    if latest is None and after_batch_id is not None:
        raise ValidationError("Reload Processing to try again.")
    scope = retry_scope(case)
    if scope is None:
        return None, False
    require_transfer_review(route_token, retry_confirmation(case, actor, scope))
    return start_case_analysis(
        actor,
        case.pk,
        submission_id=submission_id,
        scope={
            "type": "failed_retries",
            **scope,
            "external_grants": {
                op: case_grant_revision(case, op, route)
                for op, route in scope["executions"].items()
            },
        },
    )


def prepare_failed_retries(batch, case):
    checks = (
        failed_checks(case)
        .filter(created_at__lte=batch.created_at)
        .filter(Q(finished_at__isnull=True) | Q(finished_at__lte=batch.created_at))
    )
    if batch.source_cursor:
        checks = checks.filter(pk__gt=batch.source_cursor)
    page = list(checks.order_by("pk")[: RETRIES_PER_STEP + 1])
    for prior in page[:RETRIES_PER_STEP]:
        try:
            if prior.external_processing:
                _, route = retry_route(case, prior)
                revision = batch_grant_revision(batch.scope, prior.operation)
                if not revision or not case_execution_grant(
                    case, prior.operation, route, revision=revision
                ):
                    raise AnalysisError("retry_approval_required")
                if (
                    "executions" in batch.scope
                    and batch.scope["executions"].get(prior.operation) != route
                ):
                    raise AnalysisError("execution_changed")
            _, created = retry_run(
                batch.requested_by,
                case,
                prior,
                submission_id=uuid5(batch.pk, str(prior.pk)),
                require_retained_inputs=True,
                prepared=True,
                reviewed_scope=batch.scope,
            )
        except (AnalysisError, Http404, ValidationError) as error:
            code = preparation_error_code(error)
            if code == "original_route_unavailable" and prior.external_processing:
                code = "retry_external_route_unavailable"
            batch.record_preparation_error(
                error_message(code),
                run_id=str(prior.pk),
                operation=prior.operation,
            )
        else:
            batch.queued_runs += created
        batch.processed_sources += 1
        batch.source_cursor = prior.pk
    return len(page) > RETRIES_PER_STEP
