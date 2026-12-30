"""Choose a reading view for each operation at the application boundary."""

from audio.analysis import presentation as audio
from core.analysis.operations import TRANSCRIPTION_COMPARISON
from core.analysis.presentation import prioritize_measurements
from core.analysis.review_signals import REVIEW_SIGNALS
from document.analysis import comparison as pdf_comparison
from document.analysis import presentation as document
from geo.analysis import presentation as geo
from image.analysis import presentation as image
from image.analysis.ai import OCR_REVIEW_WARNING
from image.analysis.metadata import IMAGE_METADATA_WARNING
from image.analysis.plates import PLATE_REVIEW_WARNING
from phone.analysis import presentation as phone
from phone.analysis.ingest import import_selection_warning
from socialmedia import event_notices
from text.analysis import presentation as text
from text.analysis.ai import CITED_SUGGESTION_BASIS, CITED_SUGGESTION_WARNING
from text.analysis.deterministic import ENTITY_SCOPE_WARNING

# These saved notes describe methods in general. Keep coverage specific to the run.
METHOD_WARNINGS = (
    CITED_SUGGESTION_WARNING,
    ENTITY_SCOPE_WARNING,
    IMAGE_METADATA_WARNING,
    OCR_REVIEW_WARNING,
    PLATE_REVIEW_WARNING,
)

GROUPED_RESULTS = "core/analysis/result_groups.html"
RESULT_VIEWS = {
    "droid_report": (document.present, GROUPED_RESULTS),
    "image_similarity": (image.present, GROUPED_RESULTS),
    **dict.fromkeys(
        ("image_metadata", "ocr", "plate_ocr", "qr_codes"),
        (image.present, "image/analysis/results.html"),
    ),
    "bagit_receipt": (document.present, GROUPED_RESULTS),
    "native_text": (document.present, GROUPED_RESULTS),
    "email_attachments": (document.present, GROUPED_RESULTS),
    "travel_history": (document.present, GROUPED_RESULTS),
    "email_references": (document.present, GROUPED_RESULTS),
    "exhibit_inventory": (document.present, GROUPED_RESULTS),
    "document_comparison": (pdf_comparison.present, GROUPED_RESULTS),
    "event_notices": (event_notices.present, GROUPED_RESULTS),
    **dict.fromkeys(
        ("audio_metadata", "transcription", TRANSCRIPTION_COMPARISON),
        (audio.present, "audio/analysis/results.html"),
    ),
    "recording_comparison": (audio.present, GROUPED_RESULTS),
    **dict.fromkeys(
        (
            "entities",
            "identifier_link",
            "style_profiles",
            "style_change",
            "pair_authorship",
            "contact_writing_search",
            "full_writing_search",
            "copied_text",
            "source_dependence",
            "text_topics",
            "content_events",
            "narrative_relationships",
            "claim_comparison",
            "question_synthesis",
        ),
        (text.present, GROUPED_RESULTS),
    ),
    **dict.fromkeys(
        (
            "sessions",
            "comm_patterns",
            "conversation_link",
            "message_leads",
            "session_summaries",
            "conversation_import",  # Read retained HTML results; no import operation.
            "imessage_import",
            "screenshot_messages",
        ),
        (phone.present, GROUPED_RESULTS),
    ),
    **dict.fromkeys(geo.PRIMARY_FIELDS, (geo.present, GROUPED_RESULTS)),
}


def _requested_value_page(rows, query):
    for row in rows:
        if row.get("pagination", {}).get("anchor") in query:
            return True
        if _requested_value_page(
            row.get("children", []), query
        ) or _requested_value_page(row.get("examples", []), query):
            return True
    return False


def result_view(operation, items, formatter, *, query=None):
    presenter, template = RESULT_VIEWS[operation]
    groups = presenter(operation, items, formatter)
    for item in items:
        item["display_sources"] = item.get("remaining_sources", item["sources"])
        prioritize_measurements(item, "Status", "Coverage", "Reason", "Interpretation")
        item["collapse_measurements"] = bool(
            item.get("text")
            or item.get("weak_ocr_text")
            or item.get("primary_measurements")
            or item.get("messages")
            or item.get("candidate_body")
        )
        item["details_open"] = _requested_value_page(
            item["measurements"], query or {}
        ) or any(
            _requested_value_page(message["references"], query or {})
            for message in item.get("message_details", [])
        )
    return groups, template


def focused_finding_context(operation, item, data, result_warnings):
    """Disclose technical locators and shorten only recognized retained wording."""
    if operation == "question_synthesis" and item["ai_suggestion"]:
        item["label"] = item["label"].removesuffix(" · AI suggestion")
    message_ids = {
        message["source"]["id"] for message in item.get("message_details", [])
    }
    item["source_details"] = [
        source
        for source in item["display_sources"]
        if source["id"] not in message_ids
        and any(
            anchor.get("region")
            or any(
                anchor.get(key) is not None for key in ("end", "html_end", "csv_end")
            )
            for anchor in source.get("anchors", [])
        )
    ]
    values = item.get("values", {})
    if (
        operation == "content_events"
        and item["ai_suggestion"]
        and values.get("status") == "supported"
        and values.get("basis") == CITED_SUGGESTION_BASIS
        and any(source.get("excerpt") for source in item["display_sources"])
    ):
        item["citation_checked"] = True
        primary = item.get("primary_measurements", [])
        item["measurements"] = [
            row for row in primary if row["label"] in {"Status", "Basis"}
        ] + item["measurements"]
        item["primary_measurements"] = [
            row for row in primary if row["label"] not in {"Status", "Basis"}
        ]
        if item.get("review_reason") == REVIEW_SIGNALS["quoted_claim"]:
            item["review_reason"] = ""

    warnings = list(result_warnings)
    selection = data.get("metrics", {}).get("import_selection")
    coverage = ""
    if isinstance(selection, dict):
        selected = selection.get("selected_messages")
        imported = selection.get("imported_messages")
        if (
            type(selected) is int
            and type(imported) is int
            and 0 <= selected <= imported
        ):
            retained = import_selection_warning(selected, imported)
            if retained in warnings:
                warnings.remove(retained)
                coverage = (
                    f"Selected {selected} of {imported} newly imported messages. "
                    "Results cover the saved selection."
                )
    return {"finding_warnings": warnings, "finding_coverage": coverage}
