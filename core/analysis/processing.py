"""Current case work and retained processing history, separate from queue rows."""

from collections import Counter
from uuid import UUID, uuid4

from django.core.paginator import Paginator
from django.db.models import (
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    TextField,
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
from core.analysis.processing_sections import (
    ACTIVE_RUNS,
    COMPLETED_PREVIEW_LIMIT,
    NEEDS_ATTENTION_LIMIT,
    PROCESSED_RUNS,
    WorkSection,
    failure_preview,
    status_counts,
)
from core.analysis.reprocessing import MODE_LABELS
from core.analysis.retries import (
    latest_failed_retry,
    retry_notice,
    retry_scope,
)
from core.case_search.indexing import search_index_state, search_index_status
from core.evidence.queries import scoped_evidence
from core.evidence.types import KIND_LABELS, KINDS
from core.evidence_chat.processing import chat_work, later_chat_turns
from core.models import AnalysisResult, AnalysisRun, CaseAnalysisBatch, ChatTurn
from geo.address_assessments import current_address_assessments
from geo.processing import (
    FAILED_TRIPS,
    IMPORTS_AWAITING_ACTION,
    address_work,
    case_imports,
    case_trip_generations,
    trip_work,
    vehicle_import_work,
)
from geo.trip_processing import latest_generations
from people.models import Person
from phone.daily_conversations import (
    case_daily_reports,
    daily_configuration,
)
from phone.models import CallHistoryImport
from phone.processing import (
    FAILED_CALL_IMPORTS,
    call_import_work,
    case_call_imports,
    daily_work,
    private_import_work,
)
from phone.screenshot_imports import pending_screenshot_reviews
from socialmedia.models import SherlockScan
from socialmedia.processing import scan_work
from socialmedia.sherlock_jobs import (
    expired_scans,
)
from ui.live import render_live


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


def _batch_work(request, case, batch, history_page):
    all_batches = CaseAnalysisBatch.objects.filter(case=case).defer(
        "preparation_errors"
    )
    active_batches = Paginator(all_batches.filter(status="queued"), 5).get_page(
        request.GET.get(ProcessingPage.PREPARING)
    )
    history_batches = all_batches.exclude(status="queued")
    completed_batches = all_batches.filter(status="complete")
    batches = history_page(
        history_batches, ProcessingPage.BATCHES, completed=completed_batches
    )
    failed_batches = failure_preview(
        current_failed_batches(all_batches).only(
            "scope", "created_at", "status", "processed_sources", "queued_runs"
        )
    )
    recent_completed_batches = list(completed_batches[:COMPLETED_PREVIEW_LIMIT])
    _label_selected_batches(
        case,
        [batch, *active_batches, *batches, *failed_batches, *recent_completed_batches],
    )
    return WorkSection(
        all_batches.filter(status="queued"),
        status_counts(all_batches),
        failed_batches,
        {
            "completed_batches": recent_completed_batches,
            "failed_batches": failed_batches[:NEEDS_ATTENTION_LIMIT],
            "more_failed_batches": len(failed_batches) > NEEDS_ATTENTION_LIMIT,
            "active_batches": active_batches,
            "batches": batches,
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
        },
    )


def _active_work(
    request,
    all_runs,
    run_counts,
    daily,
    imports,
    calls,
    trips,
    scans,
    scan_counts,
    chat,
):
    active_work = {}
    for state in ("pending", "processing"):
        pending = state == "pending"
        work = _work_pages(
            request,
            runs=all_runs,
            reports=daily.active.order_by("day", "pk"),
            imports=imports.active,
            calls=calls.active,
            trips=trips.active,
            scans=scans,
            pending=pending,
            totals={
                "checks": run_counts,
                "daily": daily.counts,
                "imports": imports.counts,
                "calls": calls.counts,
                "trips": trips.counts,
                "sherlock": scan_counts,
            },
        )
        chat_status = "queued" if pending else "running"
        work["chat"] = (
            list(chat.active.filter(status=chat_status)[:10])
            if chat.counts.get(chat_status)
            else []
        )
        work["more_chat"] = chat.counts.get(chat_status, 0) > 10
        work["present"] = bool(work["chat"]) or any(
            work[group]["page"].paginator.count
            for group in ("checks", "daily", "imports", "calls", "trips", "sherlock")
        )
        active_work[state] = work
    return active_work


def _failed_checks(case, all_runs, run_counts, editor):
    has_failed_runs = run_counts[AnalysisRun.Status.FAILED] > 0
    failed_runs = (
        failure_preview(current_failed_runs(all_runs)) if has_failed_runs else []
    )
    scope = retry_scope(case) if has_failed_runs and editor else None
    retry_submission = retry_after = None
    if scope is not None:
        latest_retry = latest_failed_retry(case)
        if (
            latest_retry is None
            or latest_retry.status != CaseAnalysisBatch.Status.QUEUED
        ):
            retry_submission = uuid4()
            retry_after = latest_retry.pk if latest_retry else None
    return failed_runs, {
        "failed_checks": bool(failed_runs) or scope is not None,
        **(retry_notice(case, editor, scope) if scope else {}),
        "failed_runs": failed_runs[:NEEDS_ATTENTION_LIMIT],
        "retry_submission": retry_submission,
        "retry_after": retry_after,
    }


def _annotated_runs(case, case_runs):
    return case_runs.defer("parameters", "inputs").annotate(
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


def _check_history(request, case, all_runs, can_edit):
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

    def history_page(rows, parameter, size=10, *, completed=None, failed=None):
        if not show_history:
            return ()
        if completed is not None:
            if completed_only:
                rows = completed
            elif failed_only:
                rows = rows.filter(failed if failed is not None else Q(status="failed"))
        return Paginator(rows, size).get_page(request.GET.get(parameter))

    ready_messages = _message_reviews(case, all_runs, can_edit=can_edit)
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
    history_context = {
        "more_message_reviews": len(message_reviews) > 5,
        "message_reviews": message_reviews[:5],
        "completed_runs": completed_runs,
        "page_obj": page,
        "batch": batch,
        "batch_reader_url": batch_reader_url,
        "showing_message_reviews": showing_message_reviews,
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
    }
    return history_page, message_review_count, history_context


@product_login_required
@require_safe
def index(request, case_id):
    case = get_case(request.user, case_id)
    context = case_context(case, request.user)
    case_runs = AnalysisRun.objects.filter(case=case)
    all_runs = _annotated_runs(case, case_runs)
    history_page, message_review_count, history_context = _check_history(
        request, case, all_runs, context["can_edit"]
    )
    daily = daily_work(case, history_page)
    batches = _batch_work(request, case, history_context["batch"], history_page)
    imports = vehicle_import_work(request, case, history_page)
    calls = call_import_work(request, case, history_page)
    trips = trip_work(case, history_page)
    search_index = search_index_status(case)
    search_pending = search_index["status"] == "queued"
    run_counts, analysis_run_counts = _run_counts(case_runs)
    failed_runs, retry_context = _failed_checks(
        case, all_runs, run_counts, request.user if context["can_edit"] else None
    )
    chat = chat_work(case, history_page, history_context["completed_only"])
    private_counts, instagram_work = private_import_work(
        case, request.user, context["can_edit"]
    )
    scans, scan_counts, refresh_ms, scan_context = scan_work(case, history_page)
    # Delivery state can change without advancing the case's work revision.
    if private_counts["queued"]:
        refresh_ms = min(refresh_ms or 30_000, 30_000)
    active_work = _active_work(
        request,
        all_runs,
        run_counts,
        daily,
        imports,
        calls,
        trips,
        scans,
        scan_counts,
        chat,
    )
    displayed_runs = [
        *active_work["pending"]["checks"]["page"],
        *active_work["processing"]["checks"]["page"],
        *history_context["page_obj"],
        *history_context["message_reviews"],
        *history_context["completed_runs"],
        *failed_runs,
    ]
    displayed_reports = [
        *active_work["pending"]["daily"]["page"],
        *active_work["processing"]["daily"]["page"],
        *daily.failures[:NEEDS_ATTENTION_LIMIT],
        *daily.context["daily_history"],
        *daily.context["completed_reports"],
    ]
    _label_work(case, displayed_runs, displayed_reports)
    address_reviews, address_failures, address_pending_count = address_work(
        request, case
    )
    summary = _processing_summary(
        run_counts
        + Counter(chat.counts)
        + daily.counts
        + Counter(scan_counts)
        + private_counts
        + Counter(batches.counts)
        + Counter(imports.counts)
        + trips.counts,
        calls.counts,
        search_index["status"],
        message_review_count=message_review_count,
        vehicle_review_count=imports.context["vehicle_review_count"],
        instagram_review_count=private_counts["draft"],
        address_review_count=address_reviews.paginator.count,
        address_pending_count=address_pending_count,
        current_failure_count=(
            sum(
                rows[0].current_count
                for rows in (
                    failed_runs,
                    daily.failures,
                    batches.failures,
                    imports.failures,
                    trips.failures,
                    calls.failures,
                    chat.failures,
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
        | history_context
        | daily.context
        | batches.context
        | calls.context
        | imports.context
        | trips.context
        | chat.context
        | scan_context
        | retry_context
        | {
            "nav_section": "processing",
            "processing_summary": list(summary.values()),
            "completed_count": summary["completed"]["count"],
            "failed_count": summary["failed"]["count"],
            "failure_history": summary["failed"]["has_history"],
            "analysis_run_counts": analysis_run_counts,
            "analysis_run_total": sum(row["count"] for row in analysis_run_counts),
            "waiting_count": summary["waiting"]["count"],
            "running_count": summary["processing"]["count"],
            "pending_work": active_work["pending"],
            "pending_reviews": summary["review"]["count"],
            "address_reviews": address_reviews,
            "address_failures": address_failures,
            "address_pending_count": address_pending_count,
            "running_work": active_work["processing"],
            "refresh_ms": refresh_ms,
            "instagram": instagram_work,
            "partial_count": run_counts["partial"],
            "unsupported_count": run_counts["unsupported"],
            "search_index": search_index,
            "search_pending": search_pending,
            "live_pending": bool(
                run_counts["queued"]
                or run_counts["running"]
                or private_counts["queued"]
                or any(
                    chat.counts.get(s) or daily.counts.get(s) or scan_counts.get(s)
                    for s in ACTIVE_RUNS
                )
                or address_pending_count
                or batches.counts.get("queued")
                or any(
                    work["trips"]["page"].paginator.count
                    for work in active_work.values()
                )
                or search_pending
                or any(
                    work["imports"]["page"].paginator.count
                    for work in active_work.values()
                )
                or calls.counts["queued"]
                or calls.counts["running"]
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
