"""Current case work and retained processing history, separate from queue rows."""

from collections import Counter
from uuid import UUID, uuid4

from django.core.paginator import Paginator
from django.db.models import Count, Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce
from django.http import Http404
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
    active_by_status,
    failure_preview,
    status_counts,
)
from core.analysis.processing_status import (
    current_failed_batches,
    current_failed_runs,
    pending_message_reviews,
)
from core.analysis.reprocessing import MODE_LABELS
from core.analysis.retries import (
    latest_failed_retry,
    retry_notice,
    retry_scope,
)
from core.case_search.indexing import search_index_status
from core.evidence.queries import scoped_evidence
from core.evidence.types import KIND_LABELS, KINDS
from core.evidence_chat.processing import chat_work
from core.models import AnalysisResult, AnalysisRun, CaseAnalysisBatch
from geo.processing import address_work, trip_work, vehicle_import_work
from people.models import Person
from phone.processing import call_import_work, daily_work, private_import_work
from socialmedia.processing import scan_work
from ui.live import render_live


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
    sections,
    private_counts,
    index_status,
    *,
    message_reviews,
    vehicle_reviews,
    call_reviews,
    address_reviews,
    address_failures,
    address_pending,
):
    """Use the same totals as the section pages. Old failures only count in history."""
    counts = private_counts.copy()
    for section in sections:
        counts.update(section.counts)
    counts["queued"] += address_pending
    counts["complete" if index_status == "ready" else index_status] += 1
    failures = (
        sum(section.failure_count for section in sections)
        + address_failures
        + private_counts["failed"]
        + int(index_status == "failed")
    )
    return {
        "review": {
            "label": "Needs review",
            "anchor": "review-heading",
            "count": message_reviews
            + vehicle_reviews
            + private_counts["draft"]
            + call_reviews
            + address_reviews,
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
            "count": sum(counts[status] for status in PROCESSED_RUNS) - message_reviews,
        },
        "failed": {
            "label": "Failed",
            "anchor": "needs-attention-heading",
            "count": failures,
            "has_history": bool(counts["failed"]),
            "tone": "error",
        },
    }


def _batch_work(request, case, batch, history_page):
    all_batches = CaseAnalysisBatch.objects.filter(case=case).defer(
        "preparation_errors"
    )
    counts = status_counts(all_batches)
    queued = all_batches.filter(status="queued")
    active = Paginator(queued, 5)
    active.count = counts["queued"]
    active_batches = active.get_page(request.GET.get(ProcessingPage.PREPARING))
    history_batches = all_batches.exclude(status="queued")
    completed_batches = all_batches.filter(status="complete")
    batches = history_page(
        history_batches, ProcessingPage.BATCHES, completed=completed_batches
    )
    failed_batches, failure_count = failure_preview(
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
        {"queued": queued},
        counts,
        failure_count,
        {
            "completed_batches": recent_completed_batches,
            "failed_batches": failed_batches,
            "more_failed_batches": failure_count > NEEDS_ATTENTION_LIMIT,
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


def _active_work(request, checks, daily, imports, calls, trips, scans, chat):
    groups = {
        "checks": (checks, ProcessingPage.ACTIVE_CHECKS, ProcessingPage.RUNNING_CHECKS),
        "daily": (daily, ProcessingPage.ACTIVE_DAILY, ProcessingPage.RUNNING_DAILY),
        "imports": (
            imports,
            ProcessingPage.ACTIVE_IMPORTS,
            ProcessingPage.RUNNING_IMPORTS,
        ),
        "calls": (calls, ProcessingPage.PENDING_CALLS, ProcessingPage.RUNNING_CALLS),
        "trips": (trips, ProcessingPage.ACTIVE_TRIPS, ProcessingPage.RUNNING_TRIPS),
        "sherlock": (scans, ProcessingPage.QUEUED_SCANS, ProcessingPage.RUNNING_SCANS),
    }
    active = {}
    for status in ACTIVE_RUNS:
        work = {}
        for key, (section, waiting, running) in groups.items():
            parameter = waiting if status == "queued" else running
            paginator = Paginator(section.active[status], 10)
            # The section already counted its queue for the overview.
            paginator.count = section.counts.get(status, 0)
            work[key] = {
                "page": paginator.get_page(request.GET.get(parameter)),
                "parameter": parameter,
            }
        work["chat"] = list(chat.active[status][:10]) if chat.counts[status] else []
        work["more_chat"] = chat.counts[status] > 10
        work["present"] = bool(work["chat"]) or any(
            work[key]["page"].paginator.count for key in groups
        )
        active[status] = work
    return active


def _check_work(case, all_runs, run_counts, editor):
    has_failed_runs = run_counts[AnalysisRun.Status.FAILED] > 0
    failed_runs, failure_count = (
        failure_preview(current_failed_runs(all_runs)) if has_failed_runs else ([], 0)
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
    return WorkSection(
        active_by_status(all_runs),
        run_counts,
        failure_count,
        {
            "failed_checks": bool(failed_runs) or scope is not None,
            **(retry_notice(case, editor, scope) if scope else {}),
            "failed_runs": failed_runs,
            "retry_submission": retry_submission,
            "retry_after": retry_after,
        },
    )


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

    ready_messages = pending_message_reviews(case, all_runs, can_edit=can_edit)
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
    search_index = search_index_status(case, processing_actor_id=request.user.pk)
    search_pending = search_index["status"] == "queued"
    run_counts, analysis_run_counts = _run_counts(case_runs)
    checks = _check_work(
        case, all_runs, run_counts, request.user if context["can_edit"] else None
    )
    chat = chat_work(case, history_page, history_context["completed_only"])
    private_counts, instagram_work = private_import_work(
        case, request.user, context["can_edit"]
    )
    scans, refresh_ms = scan_work(case, history_page)
    # Delivery state can change without advancing the case's work revision.
    if private_counts["queued"]:
        refresh_ms = min(refresh_ms or 30_000, 30_000)
    active_work = _active_work(
        request, checks, daily, imports, calls, trips, scans, chat
    )
    displayed_runs = [
        *active_work["queued"]["checks"]["page"],
        *active_work["running"]["checks"]["page"],
        *history_context["page_obj"],
        *history_context["message_reviews"],
        *history_context["completed_runs"],
        *checks.context["failed_runs"],
    ]
    displayed_reports = [
        *active_work["queued"]["daily"]["page"],
        *active_work["running"]["daily"]["page"],
        *daily.context["failed_daily"],
        *daily.context["daily_history"],
        *daily.context["completed_reports"],
    ]
    _label_work(case, displayed_runs, displayed_reports)
    address_reviews, address_failures, address_pending_count = address_work(
        request, case
    )
    summary = _processing_summary(
        (checks, chat, daily, scans, batches, imports, trips, calls),
        private_counts,
        search_index["status"],
        message_reviews=message_review_count,
        vehicle_reviews=imports.context["vehicle_review_count"],
        call_reviews=calls.counts["review"],
        address_reviews=address_reviews.paginator.count,
        address_failures=address_failures.paginator.count,
        address_pending=address_pending_count,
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
        | scans.context
        | checks.context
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
            "pending_work": active_work["queued"],
            "pending_reviews": summary["review"]["count"],
            "address_reviews": address_reviews,
            "address_failures": address_failures,
            "address_pending_count": address_pending_count,
            "running_work": active_work["running"],
            "refresh_ms": refresh_ms,
            "instagram": instagram_work,
            "partial_count": run_counts["partial"],
            "unsupported_count": run_counts["unsupported"],
            "search_index": search_index,
            "search_pending": search_pending,
            "live_pending": bool(
                summary["waiting"]["count"] or summary["processing"]["count"]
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
        if run.operation == "identifier_link":
            run.label = "Identifier link review"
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
