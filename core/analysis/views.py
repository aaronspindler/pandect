"""Case analysis landing page and latest records."""

from django.urls import reverse
from django.views.decorators.http import require_safe

from cases import transfer
from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.catalogue import finding_queryset
from core.analysis.findings import case_highlights
from core.analysis.operations import CASE_OPERATIONS
from core.analysis.processing_status import has_failed_work, has_pending_reviews
from core.analysis.submission_views import operation_groups
from core.evidence.collection import latest_evidence
from core.important.views import recent_marks
from phone.instagram_imports import investigator_reviews
from ui.live import render_live


@product_login_required
@require_safe
def index(request, case_id):
    case = get_case(request.user, case_id)
    context = case_context(case, request.user) | {"nav_section": "analysis"}
    latest_records = latest_evidence(case)
    if context["can_edit"]:
        context.update(
            operation_groups(
                case,
                CASE_OPERATIONS,
                {},
                base_url=reverse("core:analysis:create", args=[case.pk]),
            )
        )
        context["private_imports"] = investigator_reviews(case, request.user).exclude(
            state="complete"
        )[:3]
    else:
        context["operation_groups"] = []
    latest_records.extend(case_highlights(case))
    latest_records.sort(key=lambda row: row["created_at"], reverse=True)
    return render_live(
        request,
        "core/analysis/index.html",
        context
        | {
            "latest_records": latest_records,
            "has_findings": finding_queryset(case, {}, case_wide_latest=True).exists(),
            "needs_review": context["can_edit"] and has_pending_reviews(case),
            "needs_recovery": context["can_edit"] and has_failed_work(case),
            "has_import_receipt": (
                context["is_owner"]
                and transfer.enabled()
                and transfer.receipt_for_case(request.user, case) is not None
            ),
            "recent_marks": recent_marks(case),
            "reports": (
                ("calls", "Call patterns"),
                ("vehicle-coverage", "Vehicle observation coverage"),
                ("vehicle-speed", "Vehicle speed and heading"),
                ("duplicates", "Exact file duplicates"),
            ),
        },
        collection=True,
    )
