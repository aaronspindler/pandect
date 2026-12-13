"""Describe configured external processing destinations for investigators."""

from django.core.exceptions import ValidationError
from django.utils.crypto import constant_time_compare

from core.analysis.execution import (
    MAP_TILES,
    execution_confirmation,
    execution_destination,
)
from core.analysis.model_catalog import PROVIDER_NAMES

REVIEW_TRANSFERS = (
    "Processing settings changed or were not reviewed. "
    "Review the destinations and material before starting again."
)

TRANSFER_CONTENT = {
    "text": (
        "Text and source references for summaries, claims, links, synthesis and "
        "Evidence chat. This includes relevant case history, chat questions, "
        "necessary conversation context and evidence excerpts."
    ),
    "vision": (
        "Metadata-free images, image crops and scanned PDF pages for OCR, "
        "including images selected for screenshot message extraction."
    ),
    "transcription": "Audio chunks from retained recordings for transcription.",
    "geocode": "Addresses or coordinates",
    "map_context": "Coordinates and search areas",
}


def scope_description(scope):
    if scope.get("operation") == MAP_TILES:
        return {
            "name": "Background map provider",
            "details": scope["execution"]["url"],
            "material": "Browser IP address, site origin, and viewed map areas.",
            "retention": "The provider’s cache and retention policies apply.",
        }
    if "operation" in scope:
        execution = scope["execution"]
        return {
            "name": execution["name"],
            "details": f"{execution_destination(execution)} · {execution['version']}",
            "material": TRANSFER_CONTENT[execution["purpose"]],
            "retention": "The destination’s retention policy applies.",
        }
    name = PROVIDER_NAMES.get(scope["provider"], scope["provider"])
    message_leads = scope.get("use") == "message_leads"
    if scope["url"]:
        details = f"Direct connection · {scope['url']}"
    else:
        details = f"Cloudflare AI Gateway · {scope['account']} / {scope['gateway']}"
    if scope["key_alias"]:
        details += f" · Stored key {scope['key_alias']}"
    elif scope["billing"] == "gateway-credits":
        details += " · Cloudflare credits enabled"
    return {
        "name": name,
        "purpose_label": "Automatic message leads" if message_leads else "",
        "details": details,
        "material": (
            "Pandect checks existing and newly retained messages in the background. "
            "It sends message text, reported times and participant references."
            if message_leads
            else TRANSFER_CONTENT[scope["purpose"]]
        ),
        "retention": (
            "The provider’s retention policy applies."
            if scope["retention"] == "provider-policy"
            else scope["retention"]
        ),
    }


def transfer_confirmation(case, actor, action, executions, *, indexing=None):
    """Bind an investigator's displayed notice to the routes it covers."""
    external = [
        route for route in executions if route and route["location"] == "external"
    ]
    if not external and not indexing:
        return ""
    return execution_confirmation(
        "analysis.transfers",
        [str(case.pk), str(actor.pk), str(case.external_ai_revision), action],
        [external, indexing],
    )


class TransferReviewRequired(ValidationError):
    """The current destinations need a fresh review before submission."""


def require_transfer_review(submitted, expected):
    if expected and not constant_time_compare(submitted, expected):
        raise TransferReviewRequired(REVIEW_TRANSFERS, code="review_transfers")


def transfer_details(executions):
    """Group equivalent routes without exposing settings or access credentials."""
    materials = {
        "text": "Selected text, relevant excerpts and source references",
        "vision": "Prepared images, crops or scanned document pages",
        "transcription": "Audio from selected recordings",
        "geocode": TRANSFER_CONTENT["geocode"],
        "map_context": TRANSFER_CONTENT["map_context"],
    }
    details = {}
    for execution in executions:
        if execution and execution.get("location") != "local":
            destination = execution_destination(execution)
            material = materials[execution["purpose"]]
            details[destination, material] = {
                "destination": destination,
                "material": material,
            }
    return list(details.values())
