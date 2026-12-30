"""Show the actual automatic processing routes without making a provider request."""

from django import template
from django.conf import settings

from cases.external import external_services_allowed
from core.analysis.approval import transfer_details
from core.analysis.execution import execution_destination, selected_ai_executions
from core.analysis.reprocessing import analysis_scope, reprocessing_confirmation
from core.evidence.types import FILE_KINDS, LOCATION_KINDS

register = template.Library()


@register.simple_tag
def screenshot_destination(case):
    route = selected_ai_executions(case, "screenshot_messages", {}).get("gateway")
    return execution_destination(route) if route else ""


@register.inclusion_tag("core/evidence/processing_notice.html")
def processing_notice(case, *kinds, rerun=None, actor=None):
    kinds = kinds or FILE_KINDS
    uploads_files = not rerun and bool(set(kinds).intersection(FILE_KINDS))
    scope = analysis_scope(case, kinds)
    routes = list(scope["executions"].values())
    if "text-message" in kinds and case.automatic_message_leads_enabled and not rerun:
        routes.extend(selected_ai_executions(case, "message_leads", {}).values())
    return {
        "transfers": transfer_details(routes),
        "indexing": bool(scope["search_revision"]),
        "wording_search": bool(set(kinds).difference(LOCATION_KINDS)),
        "external_allowed": external_services_allowed(case),
        "route_token": reprocessing_confirmation(
            case, actor, kinds, scope, evidence_id=rerun
        )
        if rerun
        else "",
        "remote_files": uploads_files and settings.PANDECT_MEDIA_BACKEND == "r2",
        "audit_files": uploads_files and settings.PANDECT_REQUEST_ACTIVITY_ENABLED,
    }
