"""Transient review of a supplied report against one active case document."""

from time import monotonic
from uuid import UUID

from allauth.core import ratelimit
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from cases.permissions import case_context, get_case, get_case_for_verified_user
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.evidence.queries import scoped_evidence
from core.parsers import MAX_BYTES, preview_slot, read_source, run_parser
from core.storage import verify_file_contents
from document.assemblyline import MAX_REPORT

FAILURES = {
    "input_limit": (
        422,
        "Choose a JSON report up to 1 MiB and an original up to 16 MiB.",
    ),
    "ambiguous_report": (422, "Repeated JSON keys make this report ambiguous."),
    "report_limit": (422, "The report exceeds the structure or display limits."),
    "source_changed": (
        409,
        "The retained bytes differ from a saved checksum. Check both originals.",
    ),
    "source_unavailable": (
        503,
        "An original is unavailable. Check storage and try again.",
    ),
    "preview_busy": (503, "The reader is busy. Try the comparison again shortly."),
    "parser_unavailable": (
        503,
        "The isolated reader is unavailable. Try again shortly.",
    ),
    "parser_timeout": (
        503,
        "The isolated reader ran out of time. Try a smaller report.",
    ),
}


def _compare(actor_id, report, original):
    if report.byte_size > MAX_REPORT or original.byte_size > MAX_BYTES:
        raise AnalysisError("input_limit")
    with preview_slot(actor_id, report.case_id):
        deadline = monotonic() + 3
        content, _ = read_source(
            Source(str(report.pk), "document", report),
            maximum=MAX_REPORT,
            deadline=deadline,
        )
        verify_file_contents(original, report.case_id, deadline=deadline)
        summary = run_parser("assemblyline", content)
    root = summary.get("root")
    matches = bool(root) and root == original.sha256
    if matches and summary["reported_size"] not in (None, original.byte_size):
        summary["gaps"].append("The reported root size differs from this document.")
    return {"summary": summary, "matches": matches}


@product_login_required
@require_safe
@never_cache
def assemblyline(request, case_id, evidence_id):
    case = get_case(request.user, case_id)
    documents = scoped_evidence(case, "document").filter(is_archived=False)
    report = get_object_or_404(
        documents, pk=evidence_id, original_filename__iendswith=".json"
    )
    documents = documents.exclude(pk=report.pk)
    values = {"report": report}
    status = 200
    if "original" not in request.GET:
        query = request.GET.get("q", "").strip()[:200]
        if query:
            documents = documents.filter(
                Q(title__icontains=query) | Q(original_filename__icontains=query)
            )
        page = Paginator(documents.order_by("-created_at", "pk"), 15).get_page(
            request.GET.get("page")
        )
        values.update(page=page, query=query)
    else:
        try:
            (key,) = request.GET.getlist("original")
            original = get_object_or_404(documents, pk=UUID(key))
        except ValueError:
            raise Http404 from None
        limited = ratelimit.consume_or_429(
            request, action="assemblyline_review", key=str(case.pk), limit_get=True
        )
        if limited is not None:
            return limited
        values["original"] = original
        try:
            values.update(_compare(request.user.pk, report, original))
        except AnalysisError as error:
            status, values["problem"] = FAILURES.get(
                error.code,
                (
                    422,
                    "Use an Assemblyline v4 full submission response in UTF-8 JSON.",
                ),
            )
    current = get_case_for_verified_user(request.user.pk, case_id)
    if current.activity.evidence != case.activity.evidence:
        status = 409
        values = {"problem": "Evidence changed. Reopen the report from Evidence."}
    return render(
        request,
        "document/report_review.html",
        case_context(current, request.user) | {"nav_section": "evidence"} | values,
        status=status,
    )
