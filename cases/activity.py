"""Compact status for the case navigation and live collection refreshes."""

from uuid import UUID

from django.db.models import Exists
from django.db.models.fields.json import KT
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_safe

from cases.external import external_services_allowed
from cases.models import Case
from cases.permissions import get_case, get_case_with_role
from config.access import product_login_required
from core.analysis.processing_sections import ACTIVE_RUNS, status_counts
from core.evidence_chat.processing import case_turns
from core.models import AnalysisRun, CaseAnalysisBatch, HostedSearchIndex
from geo.processing import ACTIVE_TRIPS, case_imports, case_trip_generations
from phone.instagram_imports import interrupted_publications
from phone.models import InstagramReview
from phone.processing import ACTIVE_CALL_IMPORTS, active_daily, case_call_imports
from socialmedia.processing import case_scans
from socialmedia.sherlock_jobs import ACTIVE_SCAN_STATUSES


@product_login_required
@require_safe
def stream_unavailable(request, case_id):
    """WSGI-only installations tell EventSource to use the snapshot fallback."""
    get_case(request.user, case_id)
    return HttpResponse(status=204)


def work_status(case, *, editor_id=None):
    """Shared work, plus an editor's private imports only on their own screen."""
    counts = status_counts(
        AnalysisRun.objects.filter(case=case, status__in=ACTIVE_RUNS)
    )
    active = bool(counts)
    if not active:
        pending = (
            Exists(CaseAnalysisBatch.objects.filter(case=case, status="queued"))
            | Exists(case_turns(case).filter(status__in=ACTIVE_RUNS))
            | Exists(case_imports(case).filter(status__in=ACTIVE_RUNS))
            | Exists(case_call_imports(case).filter(status__in=ACTIVE_CALL_IMPORTS))
            | Exists(case_trip_generations(case).filter(ACTIVE_TRIPS))
            | Exists(case_scans(case).filter(effective_status__in=ACTIVE_SCAN_STATUSES))
            | Exists(active_daily(case))
        )
        if editor_id is not None:
            pending |= Exists(
                InstagramReview.objects.filter(
                    ~interrupted_publications(),
                    case=case,
                    requested_by_id=editor_id,
                    state=InstagramReview.State.QUEUED,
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
    return {
        "queued": counts.get("queued", 0),
        "running": counts.get("running", 0),
        "active": active,
    }


@product_login_required
@require_safe
def status(request, case_id):
    case, role = get_case_with_role(request.user, case_id)
    if request.GET.get("access") == "1":
        # A historical reader needs revocation checks without today's case activity.
        return JsonResponse(
            {"role": role, "versions": {}},
            headers={"Cache-Control": "private, no-store"},
        )
    editor_id = request.user.pk if role in ("owner", "editor") else None
    snapshot = work_status(case, editor_id=editor_id) | {
        "role": role,
        "versions": case.activity.live_versions(),
    }
    if chat := request.GET.get("chat"):
        try:
            chat_id = UUID(chat)
        except ValueError:
            chat_id = None
        progress = (
            case_turns(case)
            .filter(chat_id=chat_id)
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
