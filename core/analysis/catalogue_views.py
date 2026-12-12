"""Read-only complete findings navigation."""

from django.views.decorators.http import require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.catalogue import catalogue_page
from core.evidence.citation_navigation import citation_link
from ui.live import render_live


@product_login_required
@require_safe
def browse(request, case_id):
    case = get_case(request.user, case_id)
    context = case_context(case, request.user) | catalogue_page(
        case, request.GET, actor=request.user, return_to_list=True
    )
    for row in context["rows"]:
        if row["sources"]:
            source = row["sources"][0]
            source["url"] = citation_link(
                source["url"],
                f"{request.get_full_path()}#finding-{row['id']}",
                case.pk,
                "Back to findings",
            )
    response = render_live(
        request,
        "core/analysis/catalogue.html",
        context | {"nav_section": "analysis"},
        collection=True,
    )
    response["Cache-Control"] = "private, no-store"
    return response
