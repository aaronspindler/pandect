"""Retain one message export, review its people, and follow atomic publication."""

import re
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from allauth.core import ratelimit
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.db.models import Count, F, Func, IntegerField, Q
from django.db.models.functions import TruncDate
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.import_checks import imported_sources
from core.analysis.navigation import history_query, processing_back_query, query_suffix
from core.analysis.operations import OPERATIONS
from core.evidence.navigation import import_intake_url
from core.evidence.queries import get_evidence, scoped_evidence
from core.evidence.source_clocks import DATE_ONLY_MESSAGE_PATTERN
from core.models import AnalysisRun, CaseAnalysisBatch
from phone.analysis.deterministic.imessage import (
    MAX_READY_ROWS,
    MAX_SOURCE_ROWS,
    message_import_roles,
    read_import_page,
)
from phone.conversations import conversation_url, reported_pair
from phone.imessage_forms import (
    IMessageConfirmForm,
    IMessagePersonForm,
    IMessageUploadForm,
)
from phone.imessage_html_batch import (
    MAX_HTML_BATCH_CONVERSATIONS,
    html_batch_submission,
    html_batch_url,
    html_manifest_url,
)
from phone.imessage_imports import confirm_import, preview_source, start_preview
from phone.import_navigation import import_back, import_origin
from phone.message_csv import (
    IMPORT_FORMAT_LABELS,
    import_file_limit,
    interpret_message_time,
)
from phone.message_import_files import (
    ATTACHMENT_FILE_REJECTED,
    attachment_manifest_sha256,
    image_review_expired,
    review_files,
    update_review_files,
)
from phone.message_import_report import read_html_report_page
from ui.live import render_live

EARLIER_ANALYSIS_MODES = {
    "local": "Local checks",
    "ai": "AI only",
    "both": "Local checks and AI",
}


def _message_links(case, message):
    if message is None:
        return {}
    if message.group_source_id:
        return {
            "group_message_url": reverse(
                "core:evidence:detail", args=(case.pk, "text-message", message.pk)
            )
        }
    return {"conversation_url": conversation_url(case, message, open_details=False)}


@product_login_required
@require_safe
def imessage_analysis_status(request, case_id, batch_id):
    case = get_case(request.user, case_id)
    batch = get_object_or_404(
        CaseAnalysisBatch,
        case=case,
        pk=batch_id,
        scope__type="messages",
        scope__automatic=True,
    )
    imported = get_object_or_404(
        AnalysisRun,
        case=case,
        pk=batch.scope["id"],
        operation="imessage_import",
        parameters__phase="import",
    )
    runs = (
        batch.runs.filter(case=case)
        .defer("parameters", "inputs")
        .annotate(execution=F("parameters___execution"))
    )
    counts = runs.aggregate(
        total=Count("pk"),
        pending=Count("pk", filter=Q(status__in=("queued", "running"))),
        completed=Count("pk", filter=Q(status__in=("complete", "empty"))),
        partial=Count("pk", filter=Q(status="partial")),
        insufficient=Count("pk", filter=Q(status="insufficient")),
        stopped=Count(
            "pk", filter=Q(status__in=("failed", "unsupported", "cancelled"))
        ),
    )
    live_pending = batch.status == "queued" or bool(counts["pending"])
    finished_count = counts["total"] - counts["pending"]
    first_message = None
    if not live_pending:
        try:
            _, published_messages = imported_sources(case, batch.scope)
        except AnalysisError, Http404:
            pass
        else:
            first_message = (
                published_messages.filter(is_archived=False)
                .order_by("communication_context__source_row")
                .first()
            )
    page = Paginator(runs, 25).get_page(request.GET.get("page"))
    for run in page:
        operation = OPERATIONS.get(run.operation)
        run.label = operation.label if operation else "Retained analysis"
        run.failure_message = error_message(run.error_code) if run.error_code else ""
    return render_live(
        request,
        "phone/imessage_analysis_status.html",
        case_context(case, request.user)
        | _message_links(case, first_message)
        | {
            "nav_section": "processing",
            "batch": batch,
            "imported": imported,
            "analysis_mode": EARLIER_ANALYSIS_MODES.get(batch.scope.get("mode")),
            "page_obj": page,
            "finished_count": finished_count,
            "completed_count": counts["completed"],
            "partial_count": counts["partial"],
            "insufficient_count": counts["insufficient"],
            "stopped_count": counts["stopped"],
            "live_pending": live_pending,
            "preparation_error": error_message(batch.error_code)
            if batch.error_code
            else "",
        },
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def imessage_upload(request, case_id, source_format="csv"):
    source_label = source_format.upper()
    case = get_case(request.user, case_id, edit=True)
    initial = {"timezone": request.user.timezone or "America/Toronto"}
    back = import_back(request, case.pk)
    back_url = back.get("back_url") or import_intake_url(request, case.pk)
    back_label = back.get("back_label", "Back to Add evidence")
    if value := request.GET.get("document"):
        try:
            document = get_evidence(case, "document", UUID(value))
        except ValueError, Http404:
            if request.method == "GET":
                raise Http404("Document not found.") from None
        else:
            if document.is_archived and request.method == "GET":
                raise Http404(f"Restore this {source_label} before importing messages.")
            if not document.is_archived:
                initial["document"] = document.pk
                back_url = reverse(
                    "core:evidence:detail", args=[case.pk, "document", document.pk]
                )
                back_label = f"Back to source {source_label}"
    form = IMessageUploadForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        case=case,
        source_format=source_format,
        filters=request.GET,
        initial=initial,
    )
    status = 200
    enhanced = (
        source_format == "html" and request.headers.get("Accept") == "application/json"
    )
    if request.method == "POST":
        status = 400
        if getattr(request, "evidence_upload_too_large", False):
            form.add_error(
                None,
                f"Choose a {source_label} file within the displayed import size limit.",
            )
        elif sum(len(request.FILES.getlist(key)) for key in request.FILES) > 1:
            form.add_error(None, f"Upload one {source_label} file at a time.")
        elif form.is_valid():
            try:
                html_batch = (
                    html_batch_submission(
                        request.user,
                        form.cleaned_data,
                        request.POST.get("batch_index", ""),
                    )
                    if enhanced
                    else None
                )
                run, created = start_preview(
                    request.user,
                    case.pk,
                    form.cleaned_data,
                    source_format=source_format,
                    html_batch=html_batch,
                )
            except ValidationError as error:
                form.add_error(None, error.messages)
                status = 409
            except AnalysisError as error:
                form.add_error(None, error_message(error.code))
                status = 409
            except OSError, DatabaseError:
                form.add_error(
                    None,
                    f"The {source_label} review could not be confirmed. "
                    "Select the same file and retry this submission.",
                )
                status = 503
            else:
                origin = import_origin(request, uploading=True)
                review_url = reverse(
                    "phone:imessage_review", args=(case.pk, run.pk), query=origin
                )
                if enhanced:
                    return JsonResponse(
                        {
                            "review_url": review_url,
                            "manifest_url": html_manifest_url(case.pk, run.pk),
                            "batch_url": html_batch_url(case.pk, run, query=origin),
                        }
                    )
                messages.success(
                    request,
                    f"{source_label} review queued."
                    if created
                    else f"This {source_label} review was already queued.",
                )
                return redirect(review_url)
        if enhanced:
            return JsonResponse(
                {
                    "error": " ".join(
                        error for errors in form.errors.values() for error in errors
                    )
                },
                status=status,
            )
    return render(
        request,
        "phone/imessage_upload.html",
        case_context(case, request.user)
        | {
            "form": form,
            "nav_section": "evidence",
            "max_bytes": import_file_limit(),
            "max_source_rows": f"{MAX_SOURCE_ROWS:,}",
            "max_ready_rows": f"{MAX_READY_ROWS:,}",
            "source_label": source_label,
            "back_url": back_url,
            "back_label": back_label,
            "html_batch_limit": MAX_HTML_BATCH_CONVERSATIONS
            if source_format == "html"
            else None,
        },
        status=status,
    )


def _reviewed_source_messages(messages, case, document, run, *, parser_version=None):
    zone = run.parameters["timezone"]
    parser_filter = (
        {"source_contexts__parser_version": parser_version} if parser_version else {}
    )
    messages = messages.filter(
        source_contexts__case=case,
        source_contexts__source_document=document,
        source_contexts__source_sha256=document.sha256,
        source_contexts__timezone=zone,
        **parser_filter,
    )
    date_filters = {
        f"export_date__{lookup}": run.parameters[field]
        for field, lookup in (("start_date", "gte"), ("end_date", "lte"))
        if run.parameters.get(field)
    }
    if date_filters:
        messages = messages.alias(
            export_date=TruncDate("occurred_at", tzinfo=ZoneInfo(zone))
        ).filter(**date_filters)
    return messages.order_by("source_contexts__source_row")


def _first_reused_message(messages, case, document, run):
    people = run.parameters.get("people", {})
    account_id = people.get("account", {}).get("id")
    correspondent_id = people.get("correspondent", {}).get("id")
    if not account_id or not correspondent_id:
        return None
    return (
        _reviewed_source_messages(messages, case, document, run)
        .filter(reported_pair(account_id, correspondent_id), is_archived=False)
        .first()
    )


def _group_imported_messages(messages, case, document, run, summary):
    # A source row retains the run that created it. Reconstruct the published
    # group selection from the verified CSV and its original review bounds.
    if run.finished_at is None:
        return messages.none()
    return (
        _reviewed_source_messages(
            messages, case, document, run, parser_version=summary["parser_version"]
        )
        .alias(
            body_bytes=Func(
                "body", function="OCTET_LENGTH", output_field=IntegerField()
            )
        )
        .filter(
            created_at__lte=run.finished_at,
            group_source_id=document.pk,
            body_bytes__lte=summary["text_limit_bytes"],
        )
    )


def _review_runs(case, run_id):
    requested = get_object_or_404(
        AnalysisRun.objects.select_related("result", "previous_run").filter(
            case=case, operation="imessage_import"
        ),
        pk=run_id,
    )
    if requested.parameters.get("phase") == "import":
        preview = get_object_or_404(
            AnalysisRun.objects.select_related("result"),
            pk=requested.parameters.get("preview_run_id"),
            case=case,
            operation="imessage_import",
            parameters__phase="preview",
        )
    else:
        preview = requested
    final = (
        AnalysisRun.objects.filter(
            case=case,
            operation="imessage_import",
            parameters__phase="import",
            parameters__preview_run_id=str(preview.pk),
        )
        .select_related("result")
        .first()
    )
    return requested, preview, final


def _review_navigation(request, case, requested, preview):
    review_query = history_query(request.GET)
    back_query = processing_back_query(review_query, batch_id=requested.batch_id)
    if "batch" not in back_query:
        review_query.pop("batch", None)
    origin = import_origin(request)
    review_query.update(origin)
    review_navigation = {
        **import_back(request, case.pk),
        "html_batch_url": html_batch_url(case.pk, preview, query=origin),
        "processing_back_url": reverse(
            "core:analysis:processing",
            args=(case.pk,),
            query=back_query,
            fragment="processing-history",
        )
        if back_query
        else "",
        "review_suffix": query_suffix(review_query),
    }
    return review_query, review_navigation


def _sample_display_times(samples, timezone_name):
    for sample in samples:
        raw = sample["values"].get("raw_timestamp", "")
        if raw and not re.fullmatch(DATE_ONLY_MESSAGE_PATTERN, raw):
            try:
                instant = interpret_message_time(raw, ZoneInfo(timezone_name))
                if instant:
                    local_time = timezone.localtime(instant)
                    sample["display_time"] = local_time
                    sample["display_zone"] = local_time.strftime("%Z %z")
            except ValueError, OverflowError, ZoneInfoNotFoundError:
                pass


def _review_report(request, case, preview, final, *, show_rows):
    current = final or preview
    is_html = preview.parameters.get("source_format") == "html"
    row_mode = request.GET.get("rows")
    unavailable_only = is_html and row_mode == "unavailable"
    excluded_only = row_mode == "excluded"
    document = None
    source_error = ""
    try:
        source = preview_source(preview, case)
        document = source.item
    except AnalysisError as error:
        source_error = error_message(error.code)
    if any(
        hasattr(run, "result") and run.result.case_id != case.pk
        for run in (preview, current)
    ):
        source_error = error_message("source_unavailable")
    data = (
        preview.result.data
        if not source_error
        and document
        and not document.is_archived
        and hasattr(preview, "result")
        else {}
    )
    legacy_preview = preview.method_version != OPERATIONS["imessage_import"].version
    samples = data.get("imessage_samples", data.get("items", [])[:3])
    final_html_data = (
        final.result.data
        if is_html and data and final and hasattr(final, "result")
        else {}
    )
    report_metrics = final_html_data.get("metrics", data.get("metrics", {}))
    excluded_count = report_metrics.get("unresolved_rows", 0) + report_metrics.get(
        "date_excluded_rows", 0
    )
    rows = Paginator(data.get("items", []), 25).get_page(request.GET.get("page"))
    if data and not legacy_preview and show_rows and request.method != "POST":
        try:
            if unavailable_only:
                total = report_metrics.get("unavailable_attachments", 0)
            elif excluded_only:
                total = excluded_count
            else:
                total = report_metrics.get("source_rows", 0)
            rows = Paginator(range(total), 25).get_page(request.GET.get("page"))
            parameters = preview.parameters | {
                "_imessage_text_limit_bytes": data["imessage"]["text_limit_bytes"],
                "_imessage_interpretation_sha256": data["imessage"][
                    "interpretation_sha256"
                ],
            }
            if is_html:
                selected, actual_total = read_html_report_page(
                    source,
                    parameters,
                    rows,
                    mode=row_mode,
                    publication=final_html_data.get("imessage", {}),
                )
            else:
                selected, actual_total, samples = read_import_page(
                    source,
                    parameters,
                    page=rows.number,
                    per_page=25,
                    excluded_only=excluded_only,
                    retained=data,
                )
            if actual_total != total:
                raise AnalysisError("imessage_source_changed")
            rows.object_list = selected
        except AnalysisError as error:
            source_error = error_message(error.code)
            data, samples = {}, []
            rows = Paginator([], 25).get_page(1)
    # Interpret only the bounded CSV samples, using the importer's own rules.
    # A calendar date has no instant to convert to a display timezone.
    if not is_html and not final and not show_rows:
        _sample_display_times(samples, preview.parameters["timezone"])
    metrics = report_metrics if data else {}
    summary = data.get("imessage", {})
    expired = (
        is_html
        and not final
        and summary.get("image_paths")
        and image_review_expired(preview)
    )
    ready = bool(
        not source_error
        and not legacy_preview
        and not expired
        and document
        and not document.is_archived
        and preview.status in ("complete", "partial")
        and metrics.get("ready_rows", 0) > 0
    )
    return ready, {
        "document": document,
        "source_error": source_error,
        "summary": summary,
        "format_label": IMPORT_FORMAT_LABELS.get(summary.get("parser_version")),
        "samples": samples,
        "metrics": metrics,
        "rows": rows,
        "excluded_count": excluded_count if metrics else 0,
        "legacy_preview": legacy_preview,
        "image_review_expired": expired,
        "source_label": "HTML" if is_html else "CSV",
    }


def _review_forms(request, case, preview, summary):
    is_group = bool(summary.get("is_group"))
    posted = request.POST if request.method == "POST" else None
    form = IMessageConfirmForm(posted, is_group=is_group)
    sender_identifiers = {
        sender["key"]: sender["id"] for sender in summary.get("senders", ())
    }
    if not is_group:
        sender_identifiers["correspondent"] = summary.get("sender_id", "")
    labels = IMessagePersonForm.person_labels(case)
    person_forms = {
        role: IMessagePersonForm(
            posted,
            case=case,
            preview=preview,
            role=role,
            prefix=role,
            labels=labels,
            sender_identifier=sender_identifiers.get(role, ""),
        )
        for role in message_import_roles(summary)
    }
    return form, person_forms


def _submit_review(request, case, preview, form, person_forms, review_query):
    # Run every form so all validation errors appear on the same page.
    valid = [candidate.is_valid() for candidate in (form, *person_forms.values())]
    if not all(valid):
        return None, 400
    try:
        final, created = confirm_import(
            request.user,
            case.pk,
            preview.pk,
            {role: person.specification() for role, person in person_forms.items()},
            reviewed_manifest=request.POST.get("attachment_manifest_sha256"),
        )
    except ValidationError as error:
        form.add_error(None, error.messages)
        return None, 409
    except AnalysisError as error:
        form.add_error(None, error_message(error.code))
        return None, 409
    except DatabaseError:
        form.add_error(
            None,
            "The import request could not be confirmed. Retry these same selections.",
        )
        return None, 503
    messages.success(
        request,
        "Message import queued."
        if created
        else "This message import was already queued.",
    )
    return redirect(
        reverse(
            "phone:imessage_review",
            args=(case.pk, final.pk),
            query=review_query,
        )
    ), 302


def _unavailable_review_message(report):
    if report["source_error"]:
        return report["source_error"]
    source_label = report["source_label"]
    document = report["document"]
    if document and document.is_archived:
        return f"Restore this {source_label} before importing messages."
    if report["legacy_preview"]:
        return (
            f"Prepare another review from the retained {source_label} "
            "before importing this earlier format."
        )
    if report["image_review_expired"]:
        return error_message("message_images_expired")
    return (
        "There are no ready messages to import. "
        f"Review the source and prepare another {source_label} review."
    )


def _publication_context(request, case, current, report):
    summary = report["summary"]
    is_group = bool(summary.get("is_group"))
    document = report["document"]
    result_data = (
        current.result.data
        if not report["source_error"] and hasattr(current, "result")
        else {}
    )
    retained_messages = scoped_evidence(case, "text-message")
    imported = retained_messages.none()
    first_message = None
    if result_data.get("import_publication_version") == 2 and document:
        if is_group:
            imported = _group_imported_messages(
                retained_messages, case, document, current, summary
            )
        else:
            imported = (
                retained_messages.filter(
                    source_contexts__case=case,
                    source_contexts__source_document=document,
                    source_contexts__source_sha256=document.sha256,
                    source_contexts__import_run=current,
                )
                .annotate(
                    source_context_id=F("source_contexts__pk"),
                    source_row=F("source_contexts__source_row"),
                    linked_existing=F("source_contexts__linked_existing"),
                )
                .order_by("source_row")
            )
        first_message = imported.filter(is_archived=False).first()
        if (
            first_message is None
            and not is_group
            and result_data.get("metrics", {}).get("reused_rows")
        ):
            first_message = _first_reused_message(
                retained_messages, case, document, current
            )
    elif result_data:
        message_ids = [
            row.get("values", {}).get("message_id")
            for row in result_data.get("items", [])
            if row.get("values", {}).get("message_id")
        ]
        imported = retained_messages.filter(pk__in=message_ids)
        first_message = imported.filter(is_archived=False).first()
    imported = Paginator(imported, 25).get_page(request.GET.get("messages_page"))
    return _message_links(case, first_message) | {
        "imported": imported,
        "publication_metrics": result_data.get("metrics", {}),
        "publication_version": result_data.get("import_publication_version"),
    }


def _media_context(request, case, preview, summary):
    paths = summary.get("image_paths", [])
    staged = review_files(preview)
    return {
        "attachment_manifest_sha256": attachment_manifest_sha256(preview, files=staged),
        "supplied_count": len(staged),
        "expected_count": len(paths),
        "attachment_file_limit": settings.PANDECT_MAX_FILE_BYTES,
        "manifest_url": html_manifest_url(case.pk, preview.pk),
        "path_page": Paginator(
            [{"path": path, "supplied": path in staged} for path in paths], 15
        ).get_page(request.GET.get("images_page")),
    }


@product_login_required
@require_http_methods(["GET", "POST"])
def imessage_review(request, case_id, run_id):
    case = get_case(request.user, case_id, edit=request.method == "POST")
    requested, preview, final = _review_runs(case, run_id)
    current = final or preview
    review_query, review_navigation = _review_navigation(
        request, case, requested, preview
    )
    if (
        request.method in {"GET", "HEAD"}
        and request.headers.get("X-Pandect-Live") == "1"
    ):
        # Poll only authorized run state and leave row navigation to the reader.
        return render_live(
            request,
            "phone/imessage_progress.html",
            {"case": case, "run": current, "final": final} | review_navigation,
        )
    is_html = preview.parameters.get("source_format") == "html"
    row_mode = request.GET.get("rows")
    unavailable_only = is_html and row_mode == "unavailable"
    excluded_only = row_mode == "excluded"
    show_rows = excluded_only or unavailable_only or request.GET.get("page") is not None
    if show_rows or request.method == "POST":
        limited = ratelimit.consume_or_429(
            request,
            action="imessage_row_review",
            key=str(case.pk),
            limit_get=True,
        )
        if limited is not None:
            return limited
    ready, report = _review_report(request, case, preview, final, show_rows=show_rows)
    form = None
    person_forms = {}
    status = 200
    if ready and (request.method == "POST" or final is None):
        form, person_forms = _review_forms(request, case, preview, report["summary"])
        if request.method == "POST":
            response, status = _submit_review(
                request, case, preview, form, person_forms, review_query
            )
            if response is not None:
                return response
    elif request.method == "POST":
        status = 409
        report["source_error"] = _unavailable_review_message(report)
    if is_html and ready and not final:
        report.update(_media_context(request, case, preview, report["summary"]))
    return render_live(
        request,
        "phone/imessage_review.html",
        case_context(case, request.user)
        | review_navigation
        | _publication_context(request, case, current, report)
        | report
        | {
            "is_html": is_html,
            "source_upload_view": "phone:imessage_html_upload"
            if is_html
            else "phone:imessage_upload",
            "nav_section": "evidence",
            "preview": preview,
            "run": current,
            "show_rows": show_rows,
            "excluded_only": excluded_only,
            "unavailable_only": unavailable_only,
            "processing_details_url": reverse(
                "core:analysis:detail",
                args=(case.pk, current.pk),
                query=review_query | {"processing": "1"},
            ),
            "form": form,
            "account_form": person_forms.get("account"),
            "correspondent_form": person_forms.get("correspondent"),
            "sender_forms": [
                (sender, person_forms[sender["key"]])
                for sender in report["summary"].get("senders", ())
                if sender["key"] in person_forms
            ],
            "can_confirm": ready and final is None,
            "final": final,
            "published": final is not None
            and current.status in ("complete", "partial"),
            "processing_error": error_message(current.error_code)
            if current.error_code
            else "",
        },
        status=status,
    )


@product_login_required
@require_http_methods(["POST"])
def imessage_image_upload(request, case_id, run_id):
    get_case(request.user, case_id, edit=True)
    enhanced = request.headers.get("Accept") == "application/json"
    discard = request.POST.get("action") in ("clear", "cancel")
    try:
        if getattr(request, "evidence_upload_too_large", False):
            raise ValidationError(
                "The attachment exceeds the configured upload limit.",
                code=ATTACHMENT_FILE_REJECTED,
            )
        state = update_review_files(
            request.user,
            case_id,
            run_id,
            path=request.POST.get("path", ""),
            upload=request.FILES.get("file"),
            discard=discard,
            include_state=enhanced and request.POST.get("include_state") == "1",
        )
    except (AnalysisError, ValidationError) as error:
        detail = (
            error_message(error.code)
            if isinstance(error, AnalysisError)
            else " ".join(error.messages)
        )
        if enhanced:
            code = getattr(error, "code", None) or "attachment_upload_blocked"
            return JsonResponse({"error": detail, "code": code}, status=409)
        messages.error(request, detail)
    except OSError, DatabaseError:
        detail = (
            "The attachment upload could not be confirmed. Retry with the same file."
        )
        if enhanced:
            return JsonResponse({"error": detail}, status=503)
        messages.error(request, detail)
    else:
        if enhanced:
            return JsonResponse({"supplied": True} | (state or {}))
        if request.POST.get("action") == "cancel":
            back = import_back(request, case_id)
            if back:
                return redirect(back["back_url"])
            if history := processing_back_query(history_query(request.GET)):
                return redirect(
                    reverse(
                        "core:analysis:processing",
                        args=(case_id,),
                        query=history,
                        fragment="processing-history",
                    )
                )
            return redirect("core:evidence:list", case_id=case_id)
        messages.success(
            request,
            "Supplied attachments cleared." if discard else "Attachment supplied.",
        )
    return redirect(
        reverse(
            "phone:imessage_review",
            args=(case_id, run_id),
            query=history_query(request.GET) | import_origin(request),
            fragment="import-images",
        )
    )
