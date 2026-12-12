"""Current case work and retained processing history, separate from queue rows."""

from collections import Counter
from uuid import UUID, uuid4

from django.core.paginator import Paginator
from django.db.models import (
    Case,
    CharField,
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    TextField,
    Value,
    When,
    Window,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce
from django.http import Http404
from django.utils import timezone
from django.views.decorators.http import require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import error_message
from core.analysis.navigation import (
    ProcessingPage,
    evidence_return_url,
    history_filters,
    query_suffix,
)
from core.analysis.operations import OPERATION_GROUPS, OPERATIONS
from core.analysis.reprocessing import MODE_LABELS
from core.analysis.retries import failed_checks, latest_failed_retry
from core.case_search.indexing import search_index_state, search_index_status
from core.evidence.queries import scoped_evidence
from core.evidence.types import KIND_LABELS, KINDS
from core.models import AnalysisResult, AnalysisRun, CaseAnalysisBatch, ChatTurn
from geo.address_assessments import current_address_assessments
from geo.models import VehicleLocationImport, VehicleTripGeneration
from geo.trip_processing import latest_generations
from people.models import Person
from phone.daily_conversations import (
    case_daily_reports,
    daily_configuration,
    daily_enabled,
)
from phone.instagram_imports import investigator_reviews
from phone.models import CallHistoryImport, InstagramReview
from phone.screenshot_imports import pending_screenshot_reviews
from socialmedia.models import SherlockScan
from socialmedia.sherlock_jobs import (
    ACTIVE_SCAN_STATUSES,
    expired_scans,
    scan_refresh_ms,
)
from ui.live import render_live

ACTIVE_RUNS = ("queued", "running")
ACTIVE_IMPORTS = ("queued", "running")
ACTIVE_CALL_IMPORTS = (
    CallHistoryImport.Status.PREPARING,
    CallHistoryImport.Status.PUBLISHING,
)
FAILED_CALL_IMPORTS = (
    CallHistoryImport.Status.PREPARE_FAILED,
    CallHistoryImport.Status.PUBLISH_FAILED,
)
IMPORTS_AWAITING_ACTION = ("pending", "review")
ACTIVE_TRIPS = Q(status__in=ACTIVE_RUNS) | Q(
    status="complete", geocode_status__in=ACTIVE_RUNS
)
FAILED_TRIPS = Q(status="failed") | Q(status="complete", geocode_status="failed")
PROCESSED_RUNS = (
    AnalysisRun.Status.COMPLETE,
    AnalysisRun.Status.PARTIAL,
    AnalysisRun.Status.EMPTY,
    AnalysisRun.Status.INSUFFICIENT,
    AnalysisRun.Status.UNSUPPORTED,
)
NEEDS_ATTENTION_LIMIT = 3
COMPLETED_PREVIEW_LIMIT = 3


def case_imports(case):
    return VehicleLocationImport.objects.filter(case=case, document__case=case)


def case_call_imports(case):
    return CallHistoryImport.objects.filter(
        case=case,
        document__case=case,
        source__case=case,
        source_sha256=F("document__sha256"),
    )


def case_trip_generations(case):
    return VehicleTripGeneration.objects.filter(
        case=case,
        vehicle__case=case,
        state__case=case,
        state__vehicle_id=F("vehicle_id"),
    )


def _message_reviews(case, all_runs, *, can_edit):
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


def later_chat_turns(case):
    return ChatTurn.objects.filter(
        case=case, chat_id=OuterRef("chat_id"), ordinal__gt=OuterRef("ordinal")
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
            | Exists(
                ChatTurn.objects.filter(
                    case=case, chat__case=case, status="failed"
                ).filter(~Exists(later_chat_turns(case)))
            )
            | Exists(
                case_imports(case).filter(status="failed", document__is_archived=False)
            )
            | Exists(
                case_call_imports(case).filter(
                    status__in=FAILED_CALL_IMPORTS, document__is_archived=False
                )
            )
            | Exists(
                case_trip_generations(case).filter(
                    FAILED_TRIPS, pk__in=latest_generations(case).values("pk")
                )
            )
            | Exists(current_address_assessments(case).filter(outcome="failed"))
            | Exists(
                case_daily_reports(case).filter(
                    current=True,
                    configuration=daily_configuration(case),
                    status="failed",
                )
            )
            | Exists(
                SherlockScan.objects.filter(
                    Q(status="failed") | expired_scans(timezone.now()),
                    person__case=case,
                )
            ),
            pk=case.pk,
        )
        .exists()
        or search_index_state(case)[1] == "failed"
    )


def has_pending_reviews(case):
    """Show the same review destinations on Case Tools and Processing."""
    messages = _message_reviews(
        case, AnalysisRun.objects.filter(case=case), can_edit=True
    )
    return (
        type(case)
        .objects.filter(
            Exists(messages)
            | Exists(
                case_imports(case).filter(
                    status__in=IMPORTS_AWAITING_ACTION, document__is_archived=False
                )
            )
            | Exists(
                case_call_imports(case).filter(
                    status=CallHistoryImport.Status.REVIEW, document__is_archived=False
                )
            )
            | Exists(
                current_address_assessments(case).filter(
                    outcome__in=("flagged", "unmapped"), reviewed_at__isnull=True
                )
            ),
            pk=case.pk,
        )
        .exists()
    )


def _run_counts(case_runs):
    counts = (
        case_runs.values_list("operation", "status")
        .annotate(count=Count("*"))
        .order_by()
    )
    statuses = Counter()
    saved = Counter()
    methods = {method for group in OPERATION_GROUPS.values() for method in group}
    for operation, status, count in counts:
        statuses[status] += count
        if operation in methods and status in PROCESSED_RUNS:
            saved[operation] += count
    rows = [
        {"label": OPERATIONS[operation].label, "count": count}
        for operation, count in saved.items()
    ]
    return statuses, sorted(
        rows, key=lambda row: (-row["count"], row["label"].casefold())
    )


def _status_counts(work, field="status"):
    return dict(work.values_list(field).annotate(count=Count("*")).order_by())


def _failure_preview(queryset):
    """Count only the actionable attempts represented in this section."""
    return list(
        queryset.annotate(current_count=Window(Count("*")))[: NEEDS_ATTENTION_LIMIT + 1]
    )


def _label_selected_batches(case, batches):
    """Use saved runs, including mixed local and external checks, for old batches."""
    selected = [
        item
        for item in batches
        if item and item.scope.get("type") == "selected_analysis"
    ]
    if not selected:
        return
    routes = {}
    for batch_id, external in (
        AnalysisRun.objects.filter(
            case=case,
            batch_id__in={item.pk for item in selected},
            previous_run__isnull=True,
        )
        .values_list("batch_id", "external_processing")
        .order_by()
        .distinct()
    ):
        routes.setdefault(batch_id, set()).add(external)
    for item in selected:
        spec = OPERATIONS.get(item.scope.get("operation"))
        item.method_label = spec.label if spec else "Selected analysis"
        locations = routes.get(item.pk)
        if locations == {True, False}:
            item.route_label = "Local and external checks"
        elif locations == {True}:
            item.route_label = "External checks"
        elif locations == {False}:
            item.route_label = "Local or private checks"
        else:
            item.route_label = "Check details unavailable"


def _trip_counts(trips):
    counts = Counter()
    trip_counts = (
        trips.values_list("status", "geocode_status")
        .annotate(count=Count("*"))
        .order_by()
    )
    for status, geocode_status, count in trip_counts:
        if status == "complete" and geocode_status in (*ACTIVE_RUNS, "failed"):
            status = geocode_status
        counts[status] += count
    return counts


def _processing_summary(
    counts,
    call_import_counts,
    index_status,
    *,
    message_review_count,
    vehicle_review_count,
    instagram_review_count=0,
    address_review_count=0,
    address_pending_count=0,
    current_failure_count=0,
):
    """Bucket each saved work record at its current processing stage."""
    counts = counts.copy()
    counts.update(call_import_counts)
    counts["queued"] += address_pending_count
    counts["complete" if index_status == "ready" else index_status] += 1
    return {
        "review": {
            "label": "Needs review",
            "anchor": "review-heading",
            "count": message_review_count
            + vehicle_review_count
            + instagram_review_count
            + call_import_counts["review"]
            + address_review_count,
        },
        "waiting": {
            "label": "Waiting",
            "anchor": "pending-heading",
            "count": counts["queued"],
        },
        "processing": {
            "label": "Processing",
            "anchor": "in-progress-heading",
            "count": counts["running"],
            "tone": "active",
        },
        "completed": {
            "label": "Finished",
            "anchor": "completed-heading",
            "count": sum(counts[status] for status in PROCESSED_RUNS)
            - message_review_count,
        },
        "failed": {
            "label": "Failed",
            "anchor": "needs-attention-heading",
            "count": current_failure_count,
            "has_history": bool(counts["failed"]),
            "tone": "error",
        },
    }


def _work_pages(
    request, *, runs, reports, imports, calls, trips, scans, pending, totals
):
    status = "queued" if pending else "running"
    pages = {
        "checks": (
            runs.filter(status=status),
            ProcessingPage.ACTIVE_CHECKS if pending else ProcessingPage.RUNNING_CHECKS,
        ),
        "daily": (
            reports.filter(
                status__in=("pending", "queued") if pending else ("running",)
            ),
            ProcessingPage.ACTIVE_DAILY if pending else ProcessingPage.RUNNING_DAILY,
        ),
        "imports": (
            imports.filter(status=status),
            ProcessingPage.ACTIVE_IMPORTS
            if pending
            else ProcessingPage.RUNNING_IMPORTS,
        ),
        "calls": (
            calls.filter(is_running=not pending),
            ProcessingPage.PENDING_CALLS if pending else ProcessingPage.RUNNING_CALLS,
        ),
        "trips": (
            trips.filter(
                Q(status=status) | Q(status="complete", geocode_status=status)
            ),
            ProcessingPage.ACTIVE_TRIPS if pending else ProcessingPage.RUNNING_TRIPS,
        ),
        "sherlock": (
            scans.filter(effective_status=status),
            ProcessingPage.QUEUED_SCANS if pending else ProcessingPage.RUNNING_SCANS,
        ),
    }
    work = {}
    for key, (rows, parameter) in pages.items():
        paginator = Paginator(rows, 10)
        # Reuse the status totals from the overview instead of counting every
        # queue twice more (waiting and running) on each live update.
        paginator.count = totals[key].get(status, 0)
        work[key] = {
            "page": paginator.get_page(request.GET.get(parameter)),
            "parameter": parameter,
        }
    return work


@product_login_required
@require_safe
def index(request, case_id):
    case = get_case(request.user, case_id)
    context = case_context(case, request.user)
    case_runs = AnalysisRun.objects.filter(case=case)
    all_runs = case_runs.defer("parameters", "inputs").annotate(
        first_kind=F("inputs__0__kind"),
        first_evidence=F("inputs__0__evidence_id"),
        second_kind=F("inputs__1__kind"),
        import_phase=F("parameters__phase"),
        execution=F("parameters___execution"),
        writing_person=Coalesce(
            F("parameters__writing_scope__person_id"),
            F("parameters__writing_scope__contact_id"),
        ),
        writing_scope_version=F("parameters__writing_scope__version"),
        has_saved_result=Exists(
            AnalysisResult.objects.filter(case=case, run=OuterRef("pk"))
        ),
    )
    runs = all_runs
    batch = None
    batch_reader_url = ""
    if value := request.GET.get("batch"):
        try:
            batch = CaseAnalysisBatch.objects.get(case=case, pk=UUID(value))
        except ValueError, CaseAnalysisBatch.DoesNotExist:
            raise Http404("Processing batch not found.") from None
        runs = runs.filter(batch=batch)
        if batch.scope.get("type") == "selected_analysis":
            batch_reader_url = evidence_return_url(case.pk, request.GET)
    filters = history_filters(request.GET)
    if "kind" in filters:
        runs = runs.filter(inputs__contains=[{"kind": filters["kind"]}])
    if "status" in filters:
        runs = runs.filter(status=filters["status"])
    elif not batch:
        runs = runs.exclude(status__in=ACTIVE_RUNS)
    outcome = None
    if not (
        batch or filters or request.GET.get("reviews") or request.GET.get("imports")
    ):
        outcome = request.GET.get("outcome")
    completed_only = outcome == "completed"
    failed_only = outcome == "failed"
    show_history = bool(
        batch
        or filters
        or completed_only
        or failed_only
        or request.GET.get("reviews") == "messages"
        or request.GET.get("imports") == "review"
        or request.GET.get("history") == "1"
        or any(
            key in request.GET
            for key in (
                ProcessingPage.CHECKS,
                ProcessingPage.DAILY,
                ProcessingPage.BATCHES,
                ProcessingPage.IMPORTS,
                ProcessingPage.CALL_IMPORTS,
                ProcessingPage.TRIPS,
                ProcessingPage.SCANS,
                ProcessingPage.CHAT_FAILURES,
            )
        )
    )

    def history_page(rows, parameter, size=10):
        if not show_history:
            return ()
        return Paginator(rows, size).get_page(request.GET.get(parameter))

    ready_messages = _message_reviews(case, all_runs, can_edit=context["can_edit"])
    completed_checks = all_runs.filter(status__in=PROCESSED_RUNS).exclude(
        pk__in=ready_messages.values("pk")
    )
    showing_message_reviews = request.GET.get("reviews") == "messages" and not batch
    if showing_message_reviews:
        runs = ready_messages
    elif completed_only:
        runs = completed_checks
    elif failed_only:
        runs = runs.filter(status="failed")
    elif not batch and not filters:
        runs = runs.exclude(pk__in=ready_messages.values("pk"))
    page = history_page(runs, ProcessingPage.CHECKS, 25)
    message_reviews = list(ready_messages[:6]) if not showing_message_reviews else []
    message_review_count = ready_messages.count()
    completed_runs = list(
        completed_checks.order_by(
            F("finished_at").desc(nulls_last=True), "-created_at", "pk"
        )[:COMPLETED_PREVIEW_LIMIT]
    )
    reports = (
        case_daily_reports(case)
        .select_related("pair")
        .defer("source_ids", "result", "execution")
    )
    current_reports = reports.filter(
        current=True, configuration=daily_configuration(case)
    )
    unfinished = ("pending", *ACTIVE_RUNS)
    active_reports = (
        current_reports.filter(status__in=unfinished)
        if daily_enabled(case)
        else reports.none()
    )
    finished_reports = reports.exclude(status__in=unfinished)
    daily_counts = Counter(_status_counts(finished_reports))
    daily_counts.update(_status_counts(active_reports))
    daily_counts["queued"] += daily_counts.pop("pending", 0)
    failed_daily = _failure_preview(
        current_reports.filter(status="failed").order_by("-updated_at", "pk")
    )
    completed_reports = finished_reports.filter(status__in=PROCESSED_RUNS).order_by(
        "-updated_at", "pk"
    )
    history_reports = finished_reports.order_by("-updated_at", "pk")
    if completed_only:
        history_reports = completed_reports
    elif failed_only:
        history_reports = history_reports.filter(status="failed")
    daily_history = history_page(history_reports, ProcessingPage.DAILY)
    all_batches = CaseAnalysisBatch.objects.filter(case=case).defer(
        "preparation_errors"
    )
    active_batches = Paginator(all_batches.filter(status="queued"), 5).get_page(
        request.GET.get(ProcessingPage.PREPARING)
    )
    history_batches = all_batches.exclude(status="queued")
    completed_batches = all_batches.filter(status="complete")
    if completed_only:
        history_batches = completed_batches
    elif failed_only:
        history_batches = history_batches.filter(status="failed")
    batches = history_page(history_batches, ProcessingPage.BATCHES)
    failed_batches = _failure_preview(
        current_failed_batches(all_batches).only(
            "scope", "created_at", "status", "processed_sources", "queued_runs"
        )
    )
    recent_completed_batches = list(completed_batches[:COMPLETED_PREVIEW_LIMIT])
    _label_selected_batches(
        case,
        [batch, *active_batches, *batches, *failed_batches, *recent_completed_batches],
    )
    imports = case_imports(case).select_related("document")
    imports = imports.only(
        "id",
        "document__title",
        "document__is_archived",
        "status",
        "phase",
        "created_at",
        "processed_rows",
        "row_count",
    )
    imports_in_progress = imports.filter(status__in=ACTIVE_IMPORTS)
    actionable_import = Q(
        status__in=IMPORTS_AWAITING_ACTION, document__is_archived=False
    )
    imports_awaiting_action = imports.filter(actionable_import)
    import_reviews = list(imports_awaiting_action[:6])
    failed_imports = _failure_preview(
        imports.filter(status="failed", document__is_archived=False)
    )
    showing_import_reviews = request.GET.get("imports") == "review"
    history_imports = (
        imports_awaiting_action
        if showing_import_reviews
        else imports.exclude(Q(status__in=ACTIVE_IMPORTS) | actionable_import)
    )
    completed_imports = imports.filter(status="complete")
    if completed_only:
        history_imports = completed_imports
    elif failed_only:
        history_imports = history_imports.filter(status="failed")
    import_history = history_page(history_imports, ProcessingPage.IMPORTS, 25)
    call_imports = (
        case_call_imports(case)
        .select_related("document")
        .only(
            "document__title",
            "document__is_archived",
            "source_label",
            "created_at",
            "status",
            "is_running",
        )
    )
    active_call_imports = call_imports.filter(status__in=ACTIVE_CALL_IMPORTS)
    call_imports_to_review = call_imports.filter(
        status=CallHistoryImport.Status.REVIEW,
        document__is_archived=False,
    )
    failed_call_imports = _failure_preview(
        call_imports.filter(status__in=FAILED_CALL_IMPORTS, document__is_archived=False)
    )
    call_import_counts = call_imports.aggregate(
        queued=Count("pk", filter=Q(status__in=ACTIVE_CALL_IMPORTS, is_running=False)),
        running=Count("pk", filter=Q(status__in=ACTIVE_CALL_IMPORTS, is_running=True)),
        complete=Count("pk", filter=Q(status=CallHistoryImport.Status.COMPLETED)),
        failed=Count("pk", filter=Q(status__in=FAILED_CALL_IMPORTS)),
        review=Count(
            "pk",
            filter=Q(
                status=CallHistoryImport.Status.REVIEW, document__is_archived=False
            ),
        ),
    )
    history_calls = call_imports
    completed_calls = call_imports.filter(status=CallHistoryImport.Status.COMPLETED)
    if completed_only:
        history_calls = completed_calls
    elif failed_only:
        history_calls = history_calls.filter(status__in=FAILED_CALL_IMPORTS)
    call_import_history = history_page(history_calls, ProcessingPage.CALL_IMPORTS, 25)
    current_trip = Q(pk__in=latest_generations(case).values("pk"))
    trip_generations = (
        case_trip_generations(case)
        .select_related("vehicle")
        .defer("cursor", "carry", "metrics")
        .annotate(is_latest=current_trip)
    )
    history_trips = trip_generations.exclude(ACTIVE_TRIPS)
    completed_trips = history_trips.filter(status="complete").exclude(FAILED_TRIPS)
    if completed_only:
        history_trips = completed_trips
    elif failed_only:
        history_trips = history_trips.filter(FAILED_TRIPS)
    trip_history = history_page(history_trips, ProcessingPage.TRIPS)
    failed_trips = _failure_preview(trip_generations.filter(FAILED_TRIPS, current_trip))
    search_index = search_index_status(case)
    search_pending = search_index["status"] == "queued"
    run_counts, analysis_run_counts = _run_counts(case_runs)
    has_failed_runs = run_counts[AnalysisRun.Status.FAILED] > 0
    failed_runs = (
        _failure_preview(current_failed_runs(all_runs)) if has_failed_runs else []
    )
    can_retry_failed = (
        has_failed_runs and context["can_edit"] and failed_checks(case).exists()
    )
    retry_submission = retry_after = None
    if can_retry_failed:
        latest_retry = latest_failed_retry(case)
        if (
            latest_retry is None
            or latest_retry.status != CaseAnalysisBatch.Status.QUEUED
        ):
            retry_submission = uuid4()
            retry_after = latest_retry.pk if latest_retry else None
    chat_turns = (
        ChatTurn.objects.filter(case=case, chat__case=case)
        .order_by("-created_at")
        .only("id", "chat_id", "question", "status", "total", "reviewed", "mode")
    )
    chat_counts = _status_counts(chat_turns)
    failed_chat = chat_turns.filter(status="failed")
    current_chat_failures = (
        _failure_preview(failed_chat.filter(~Exists(later_chat_turns(case))))
        if chat_counts.get("failed")
        else []
    )
    instagram = (
        investigator_reviews(case, request.user).annotate(
            stage=Case(
                When(state="queued", interrupted=True, then=Value("failed")),
                default=F("state"),
            )
        )
        if context["can_edit"]
        else InstagramReview.objects.none()
    )
    private_counts = (
        Counter(_status_counts(instagram, "stage"))
        if context["can_edit"]
        else Counter()
    )
    instagram_work = {
        stage: instagram.filter(stage=stage)[:5]
        for stage in ("draft", "queued", "failed", "complete")
        if private_counts[stage]
    }
    scan_as_of = timezone.now()
    scans = (
        SherlockScan.objects.filter(person__case=case)
        .select_related("person")
        .annotate(
            effective_status=Case(
                When(expired_scans(scan_as_of), then=Value("failed")),
                default="status",
                output_field=CharField(),
            )
        )
    )
    scan_counts = _status_counts(scans, "effective_status")
    scan_deadline = None
    if any(scan_counts.get(status) for status in ACTIVE_SCAN_STATUSES):
        scan_deadline = (
            scans.filter(effective_status__in=ACTIVE_SCAN_STATUSES)
            .order_by("expires_at")
            .values_list("expires_at", flat=True)
            .first()
        )
    refresh_ms = scan_refresh_ms(scan_deadline) if scan_deadline else None
    # Delivery state can change without advancing the case's work revision.
    if private_counts["queued"]:
        refresh_ms = min(refresh_ms or 30_000, 30_000)
    completed_scans = scans.filter(effective_status="complete")
    failed_scans = scans.filter(effective_status="failed")
    scan_history = scans.exclude(effective_status__in=ACTIVE_RUNS)
    if completed_only:
        scan_history = completed_scans
    elif failed_only:
        scan_history = failed_scans
    import_counts = _status_counts(imports)
    trip_counts = _trip_counts(trip_generations)
    active_work = {}
    for state in ("pending", "processing"):
        pending = state == "pending"
        work = _work_pages(
            request,
            runs=all_runs,
            reports=active_reports.order_by("day", "pk"),
            imports=imports_in_progress,
            calls=active_call_imports,
            trips=trip_generations,
            scans=scans,
            pending=pending,
            totals={
                "checks": run_counts,
                "daily": daily_counts,
                "imports": import_counts,
                "calls": call_import_counts,
                "trips": trip_counts,
                "sherlock": scan_counts,
            },
        )
        chat_status = "queued" if pending else "running"
        work["chat"] = (
            list(chat_turns.filter(status=chat_status)[:10])
            if chat_counts.get(chat_status)
            else []
        )
        work["more_chat"] = chat_counts.get(chat_status, 0) > 10
        work["present"] = bool(work["chat"]) or any(
            work[group]["page"].paginator.count
            for group in ("checks", "daily", "imports", "calls", "trips", "sherlock")
        )
        active_work[state] = work
    displayed_runs = [
        *active_work["pending"]["checks"]["page"],
        *active_work["processing"]["checks"]["page"],
        *page,
        *message_reviews[:5],
        *completed_runs,
        *failed_runs,
    ]
    recent_completed_reports = list(completed_reports[:COMPLETED_PREVIEW_LIMIT])
    displayed_reports = [
        *active_work["pending"]["daily"]["page"],
        *active_work["processing"]["daily"]["page"],
        *failed_daily[:NEEDS_ATTENTION_LIMIT],
        *daily_history,
        *recent_completed_reports,
    ]
    _label_work(case, displayed_runs, displayed_reports)
    vehicle_review_count = imports_awaiting_action.count()
    address_assessments = current_address_assessments(case).order_by(
        "-updated_at", "pk"
    )
    needs_review = Q(outcome__in=("flagged", "unmapped"), reviewed_at__isnull=True)
    failed_address = Q(outcome="failed")
    queued_address = Q(outcome="queued")
    address_counts = address_assessments.filter(
        needs_review | failed_address | queued_address
    ).aggregate(
        review=Count("pk", filter=needs_review),
        failed=Count("pk", filter=failed_address),
        queued=Count("pk", filter=queued_address),
    )
    review_pages = Paginator(address_assessments.filter(needs_review), 5)
    failure_pages = Paginator(address_assessments.filter(failed_address), 5)
    # Reuse the grouped totals for both page bounds and the overview.
    review_pages.count = address_counts["review"]
    failure_pages.count = address_counts["failed"]
    address_reviews = review_pages.get_page(
        request.GET.get(ProcessingPage.ADDRESS_REVIEWS)
    )
    address_failures = failure_pages.get_page(
        request.GET.get(ProcessingPage.ADDRESS_FAILURES)
    )
    address_pending_count = address_counts["queued"]
    summary = _processing_summary(
        run_counts
        + Counter(chat_counts)
        + daily_counts
        + Counter(scan_counts)
        + private_counts
        + Counter(_status_counts(all_batches))
        + Counter(import_counts)
        + trip_counts,
        call_import_counts,
        search_index["status"],
        message_review_count=message_review_count,
        vehicle_review_count=vehicle_review_count,
        instagram_review_count=private_counts["draft"],
        address_review_count=address_reviews.paginator.count,
        address_pending_count=address_pending_count,
        current_failure_count=(
            sum(
                rows[0].current_count
                for rows in (
                    failed_runs,
                    failed_daily,
                    failed_batches,
                    failed_imports,
                    failed_trips,
                    failed_call_imports,
                    current_chat_failures,
                )
                if rows
            )
            + address_failures.paginator.count
            + private_counts["failed"]
            + scan_counts.get("failed", 0)
            + int(search_index["status"] == "failed")
        ),
    )
    return render_live(
        request,
        "core/analysis/processing.html",
        context
        | {
            "nav_section": "processing",
            "processing_summary": list(summary.values()),
            "completed_count": summary["completed"]["count"],
            "failed_count": summary["failed"]["count"],
            "failure_history": summary["failed"]["has_history"],
            "analysis_run_counts": analysis_run_counts,
            "analysis_run_total": sum(row["count"] for row in analysis_run_counts),
            "page_obj": page,
            "waiting_count": summary["waiting"]["count"],
            "running_count": summary["processing"]["count"],
            "pending_work": active_work["pending"],
            "pending_reviews": summary["review"]["count"],
            "address_reviews": address_reviews,
            "address_failures": address_failures,
            "address_pending_count": address_pending_count,
            "running_work": active_work["processing"],
            "daily_history": daily_history,
            "failed_daily": failed_daily[:NEEDS_ATTENTION_LIMIT],
            "more_failed_daily": len(failed_daily) > NEEDS_ATTENTION_LIMIT,
            "completed_runs": completed_runs,
            "completed_reports": recent_completed_reports,
            "completed_batches": recent_completed_batches,
            "completed_imports": completed_imports[:COMPLETED_PREVIEW_LIMIT],
            "completed_calls": completed_calls[:COMPLETED_PREVIEW_LIMIT],
            "completed_trips": completed_trips[:COMPLETED_PREVIEW_LIMIT],
            "completed_scans": completed_scans[:COMPLETED_PREVIEW_LIMIT],
            "failed_scans": failed_scans[:NEEDS_ATTENTION_LIMIT],
            "refresh_ms": refresh_ms,
            "scan_history": history_page(scan_history, ProcessingPage.SCANS),
            "completed_chat": chat_turns.filter(status="complete")[
                :COMPLETED_PREVIEW_LIMIT
            ],
            "failed_chat": current_chat_failures[:NEEDS_ATTENTION_LIMIT],
            "more_failed_chat": len(current_chat_failures) > NEEDS_ATTENTION_LIMIT,
            "chat_failure_history": history_page(
                failed_chat, ProcessingPage.CHAT_FAILURES
            )
            if not completed_only and chat_counts.get("failed")
            else (),
            "instagram": instagram_work,
            "partial_count": run_counts["partial"],
            "unsupported_count": run_counts["unsupported"],
            "message_reviews": message_reviews[:5],
            "more_message_reviews": len(message_reviews) > 5,
            "showing_message_reviews": showing_message_reviews,
            "import_reviews": import_reviews[:5],
            "more_import_reviews": len(import_reviews) > 5,
            "showing_import_reviews": showing_import_reviews,
            "failed_checks": bool(failed_runs or can_retry_failed),
            "failed_runs": failed_runs[:NEEDS_ATTENTION_LIMIT],
            "retry_submission": retry_submission,
            "retry_after": retry_after,
            "failed_batches": failed_batches[:NEEDS_ATTENTION_LIMIT],
            "more_failed_batches": len(failed_batches) > NEEDS_ATTENTION_LIMIT,
            "failed_imports": failed_imports[:NEEDS_ATTENTION_LIMIT],
            "more_failed_imports": len(failed_imports) > NEEDS_ATTENTION_LIMIT,
            "failed_trips": failed_trips[:NEEDS_ATTENTION_LIMIT],
            "more_failed_trips": len(failed_trips) > NEEDS_ATTENTION_LIMIT,
            "search_index": search_index,
            "search_pending": search_pending,
            "live_pending": bool(
                run_counts["queued"]
                or run_counts["running"]
                or private_counts["queued"]
                or any(
                    chat_counts.get(s) or daily_counts.get(s) or scan_counts.get(s)
                    for s in ACTIVE_RUNS
                )
                or address_pending_count
                or active_batches.paginator.count
                or any(
                    work["trips"]["page"].paginator.count
                    for work in active_work.values()
                )
                or search_pending
                or any(
                    work["imports"]["page"].paginator.count
                    for work in active_work.values()
                )
                or call_import_counts["queued"]
                or call_import_counts["running"]
            ),
            "active_batches": active_batches,
            "import_history": import_history,
            "call_reviews": Paginator(call_imports_to_review, 10).get_page(
                request.GET.get(ProcessingPage.CALL_REVIEWS)
            ),
            "failed_call_imports": failed_call_imports[:NEEDS_ATTENTION_LIMIT],
            "more_failed_call_imports": len(failed_call_imports)
            > NEEDS_ATTENTION_LIMIT,
            "call_import_history": call_import_history,
            "trip_history": trip_history,
            "batches": batches,
            "batch": batch,
            "batch_reader_url": batch_reader_url,
            "reprocessing_mode": MODE_LABELS.get(batch.scope.get("mode"))
            if batch and batch.scope.get("type") == "reprocess"
            else "",
            "batch_error_message": error_message(batch.error_code)
            if batch and batch.error_code
            else "",
            "batch_failures": [
                failure
                | {
                    "operation_label": OPERATIONS[failure["operation"]].label
                    if failure.get("operation") in OPERATIONS
                    else ""
                }
                for failure in batch.preparation_errors
            ]
            if batch
            else [],
            "history_filters": filters,
            "show_history": show_history,
            "completed_only": completed_only,
            "failed_only": failed_only,
            "history_suffix": query_suffix(
                ({"reviews": "messages"} if showing_message_reviews else filters)
                | ({"outcome": outcome} if completed_only or failed_only else {})
                | ({"history_page": page.number} if page and page.number > 1 else {})
                | ({"batch": batch.pk} if batch else {})
                | (
                    {"return_evidence": request.GET["return_evidence"]}
                    if batch_reader_url
                    else {}
                )
                or {"history": "1"}
            ),
            "evidence_kinds": KIND_LABELS.items(),
            "statuses": AnalysisRun.Status.choices,
        },
    )


def _label_work(case, runs, reports):
    people = {
        str(person.pk): str(person)
        for person in Person.objects.filter(
            case=case,
            pk__in={
                run.writing_person
                for run in runs
                if run.writing_scope_version in {1, 2}
            }
            | {
                person_id
                for report in reports
                for person_id in (
                    report.pair.first_person_id,
                    report.pair.second_person_id,
                )
            },
        ).only("first_name", "last_name", "email", "phone_number")
    }
    for report in reports:
        report.first_person = people.get(str(report.pair.first_person_id))
        report.second_person = people.get(str(report.pair.second_person_id))
    titles = {}
    for kind in {run.first_kind for run in runs} & KINDS.keys():
        titles.update(
            {
                (kind, str(pk)): title
                for pk, title in scoped_evidence(case, kind)
                .filter(
                    pk__in=[
                        run.first_evidence for run in runs if run.first_kind == kind
                    ],
                    is_archived=False,
                )
                .values_list("pk", "title")
            }
        )
    for run in runs:
        operation = OPERATIONS.get(run.operation)
        run.label = operation.label if operation else "Retained analysis"
        if run.operation == "imessage_import" and run.import_phase == "preview":
            run.label = "Prepare message review"
        run.failure_message = error_message(run.error_code) if run.error_code else ""
        if run.writing_scope_version in {1, 2}:
            run.source_title = people.get(run.writing_person, "Selected messages")
        else:
            run.source_title = titles.get(
                (run.first_kind, run.first_evidence), "Source unavailable"
            )
            if run.second_kind:
                run.source_title += " and other selected sources"
