"""Show the actual automatic processing routes without making a provider request."""

from django import template
from django.conf import settings

from cases.external import external_services_allowed
from core.analysis.approval import transfer_details
from core.analysis.execution import execution_destination, selected_ai_executions
from core.analysis.reprocessing import analysis_scope
from core.case_search.cloudflare import configured_destination
from core.evidence.types import FILE_KINDS

register = template.Library()


@register.simple_tag
def screenshot_destination(case):
    route = selected_ai_executions(case, "screenshot_messages", {}).get("gateway")
    return execution_destination(route) if route else ""


@register.inclusion_tag("core/evidence/processing_notice.html")
def processing_notice(case, *kinds, rerun=False):
    kinds = kinds or FILE_KINDS
    routes = list(analysis_scope(case, kinds)["executions"].values())
    if "text-message" in kinds and case.automatic_message_leads_enabled and not rerun:
        routes.extend(selected_ai_executions(case, "message_leads", {}).values())
    allowed = external_services_allowed(case)
    return {
        "transfers": transfer_details(routes),
        "indexing": allowed and bool(configured_destination()),
        "external_allowed": allowed,
        "rerun": rerun,
        "remote_files": not rerun
        and settings.PANDECT_MEDIA_BACKEND == "r2"
        and bool(set(kinds).intersection(FILE_KINDS)),
    }
