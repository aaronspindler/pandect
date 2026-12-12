"""Compact status for the case navigation and live collection refreshes."""

from uuid import UUID

from django.db.models import Count, Exists
from django.db.models.fields.json import KT
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_safe

from cases.external import external_services_allowed
from cases.models import Case
from cases.permissions import get_case, get_case_with_role
from config.access import product_login_required
from core.analysis.processing_sections import ACTIVE_RUNS
from core.models import AnalysisRun, CaseAnalysisBatch, ChatTurn, HostedSearchIndex
from geo.processing import (
    ACTIVE_IMPORTS,
    ACTIVE_TRIPS,
    case_imports,
    case_trip_generations,
)
from phone.daily_conversations import (
    case_daily_reports,
    daily_configuration,
    daily_enabled,
)
from phone.instagram_imports import interrupted_publications
from phone.models import InstagramReview
from phone.processing import ACTIVE_CALL_IMPORTS, case_call_imports
from socialmedia.models import SherlockScan
from socialmedia.sherlock_jobs import ACTIVE_SCAN_STATUSES, expired_scans


@product_login_required
@require_safe
def stream_unavailable(request, case_id):
    """WSGI-only installations tell EventSource to use the snapshot fallback."""
    get_case(request.user, case_id)
    return HttpResponse(status=204)


@product_login_required
@require_safe
def status(request, case_id):
    case, role = get_case_with_role(request.user, case_id)
    runs = (
        AnalysisRun.objects.filter(case=case, status__in=ACTIVE_RUNS)
        .values("status")
        .annotate(count=Count("*"))
        .order_by()
    )
    counts = {row["status"]: row["count"] for row in runs}
    active = bool(counts)
    if not active:
        pending = (
            Exists(CaseAnalysisBatch.objects.filter(case=case, status="queued"))
            | Exists(
                ChatTurn.objects.filter(
                    case=case, chat__case=case, status__in=ACTIVE_RUNS
                )
            )
            | Exists(case_imports(case).filter(status__in=ACTIVE_IMPORTS))
            | Exists(case_call_imports(case).filter(status__in=ACTIVE_CALL_IMPORTS))
            | Exists(case_trip_generations(case).filter(ACTIVE_TRIPS))
            | Exists(
                SherlockScan.objects.filter(
                    ~expired_scans(),
                    person__case=case,
                    status__in=ACTIVE_SCAN_STATUSES,
                )
            )
        )
        if role in ("owner", "editor"):
            pending |= Exists(
                InstagramReview.objects.filter(
                    ~interrupted_publications(),
                    case=case,
                    requested_by=request.user,
                    state=InstagramReview.State.QUEUED,
                )
            )
        if daily_enabled(case):
            pending |= Exists(
                case_daily_reports(case).filter(
                    current=True,
                    configuration=daily_configuration(case),
                    status__in=("pending", *ACTIVE_RUNS),
                )
            )
        if external_services_allowed(case):
            pending |= Exists(
                HostedSearchIndex.objects.filter(
                    case_key=case.pk,
                    revision=case.external_ai_revision,
                    status="queued",
                    retired=False,
                )
            )
        active = Case.objects.filter(pending, pk=case.pk).exists()
    snapshot = {
        "role": role,
        "queued": counts.get("queued", 0),
        "running": counts.get("running", 0),
        "active": active,
        "versions": case.activity.versions(),
    }
    if chat := request.GET.get("chat"):
        try:
            chat_id = UUID(chat)
        except ValueError:
            chat_id = None
        progress = (
            ChatTurn.objects.filter(case=case, chat__case=case, chat_id=chat_id)
            .order_by("-ordinal")
            .values_list(
                "pk",
                "status",
                "mode",
                "reviewed",
                "total",
                "gaps",
                KT("activity__revision"),
            )
            .first()
        )
        snapshot["chat_progress"] = progress[:-1] if progress else None
        snapshot["chat_activity"] = progress[-1] if progress else None
    response = JsonResponse(snapshot)
    response["Cache-Control"] = "private, no-store"
    return response
