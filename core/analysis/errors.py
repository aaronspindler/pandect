"""Safe processing failures; never persist parser/provider exception strings."""


class AnalysisError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


VERIFICATION_STATUS = {
    "original_review_rate_limit": 429,
    "order_review_limit": 422,
    "order_review_rate_limit": 429,
    "reference_review_rate_limit": 429,
    "preview_busy": 503,
}


MODEL_CITATION_FAILURE = (
    "The AI suggestions did not have verifiable source citations. "
    "Try again or choose fewer sources."
)

MODEL_VALIDATION_MESSAGES = {
    "chat_budget_exhausted": (
        "This question reached its model usage limit. Ask a narrower follow-up."
    ),
    "model_content_limit": (
        "The selected text exceeds the limit for this analysis. Choose fewer "
        "or shorter sources."
    ),
    "model_result_structure": (
        "The AI response did not have the expected format. Try again or choose "
        "fewer sources."
    ),
    "model_suggestion_citations": MODEL_CITATION_FAILURE,
    "model_citation_structure": MODEL_CITATION_FAILURE,
    "model_citation_source": MODEL_CITATION_FAILURE,
    "model_quote_offset_required": MODEL_CITATION_FAILURE,
    "model_quote_mismatch": MODEL_CITATION_FAILURE,
}


ERROR_MESSAGES = {
    "invalid_recording_pair": (
        "Choose two different recordings, or two saved transcript versions "
        "of the same recording. Each source needs retained audio."
    ),
    "invalid_audio_comparison": (
        "Choose valid reviewed intervals within a supported recording."
    ),
    "transcription_review_required": (
        "Start a new comparison from the original transcript "
        "and review the audio transfer."
    ),
    "analysis_capacity": (
        "Analysis has reached its submission limit. Wait for queued work to finish "
        "or try again tomorrow."
    ),
    "gateway_usage_limit": (
        "External AI has reached its daily usage limit. Try again after the next "
        "UTC day begins."
    ),
    "report_budget_exhausted": (
        "This report took too long. Choose a vehicle or a shorter date range."
    ),
    "report_request_limit": "Reports are busy. Try again shortly.",
    "message_lead_interrupted": (
        "The message lead check stopped before it saved a result. "
        "Review its latest attempt in Processing."
    ),
    "chat_agent_not_configured": (
        "Ask the operator to configure the Cloudflare investigation Worker."
    ),
    "chat_agent_cutover": "Ask a new question to use the Cloudflare agent.",
    "chat_agent_unavailable": (
        "The Cloudflare investigation service is unavailable. Retry this question."
    ),
    **MODEL_VALIDATION_MESSAGES,
    "imessage_invalid_format": (
        "This file does not match a supported message CSV profile. "
        "Use an 18-column iMessage or 15-column WhatsApp UTF-8 CSV. "
        "Optional columns are Quoted text and, with it, Previous text."
    ),
    "imessage_multiple_chats": (
        "This export contains more than one chat label. "
        "Export one conversation and prepare a new review."
    ),
    "imessage_sender_limit": (
        "This group has more than 100 incoming senders in the selected dates. "
        "Review a shorter date range."
    ),
    "imessage_import_limit": (
        "This file exceeds the import size or field length limits. "
        "Review the file size and individual fields before trying again."
    ),
    "imessage_source_row_limit": (
        "This export has more than 250,000 source rows. "
        "Export a shorter conversation span."
    ),
    "imessage_publication_limit": (
        "The selected dates exceed the message import limits. "
        "Review a shorter date range."
    ),
    "grouping_scope_changed": (
        "The conversation changed while its sessions were being grouped. "
        "Open the conversation and group the current messages again."
    ),
    "direct_messages_required": (
        "This analysis uses person-to-person messages. "
        "Choose a direct message or select a text analysis for group messages."
    ),
    "message_images_expired": (
        "This attachment review expired. Prepare a new review from the retained HTML "
        "and choose the attachments folder again."
    ),
    "message_attachment_capacity": (
        "The attachments could not be saved within the available evidence storage. "
        "Check storage capacity and retry the import."
    ),
    "imessage_source_changed": (
        "The retained export no longer matches the reviewed original. "
        "Retain the correct source and prepare a new review."
    ),
    "imessage_conflict": (
        "An imported row or person association conflicts with this confirmation. "
        "Review the retained messages and selected people before preparing "
        "another import."
    ),
    "imessage_invalid_confirmation": (
        "This import no longer agrees with its prepared review. "
        "Return to the retained export and prepare a new review."
    ),
    "import_membership_unknown": (
        "This historical import does not record which messages were newly added. "
        "Open retained messages to run local checks individually, or use case checks."
    ),
    "retry_approval_required": (
        "External service settings changed. Start another run with the "
        "current settings."
    ),
    "original_route_unavailable": "The service for this run is unavailable.",
    "retry_external_route_unavailable": (
        "The external service is unavailable. Check External services in Case settings."
    ),
    "automatic_message_leads_disabled": "Automatic message leads are turned off.",
    "plate_image_required": "Choose one original JPEG or PNG image for plate search.",
    "plate_detector_unavailable": (
        "Local plate detection is unavailable. Ask the operator to sync the "
        "locked dependencies or rebuild the application and worker images."
    ),
    "execution_changed": (
        "Processing settings changed after this run was queued. Ask the operator "
        "to check the selected service and model, then start another run to "
        "record the current settings."
    ),
    # Keep historical result pages readable after retiring the old runtime.
    "local_ai_not_configured": "The former local AI service was unconfigured.",
    "local_ai_model_changed": "The former local model no longer matched its pin.",
    "local_ai_authentication": "The former local service rejected authorization.",
    "local_ai_busy": "The former local service was busy.",
    "local_ai_unavailable": "The former local service was unavailable.",
    "local_ai_invalid_input": "The former local service rejected the selected input.",
    "local_ai_invalid_response": "The local model response failed validation.",
    "local_ai_input_limit": "The request exceeded the former model input limit.",
    "local_ai_output_limit": "The response exceeded the former model output limit.",
    "local_ai_context_limit": "The request exceeded the former model context limit.",
    "ocr_not_installed": "The former OCR engine was unavailable.",
    "ocr_failed": "The former OCR engine could not complete this run.",
    "ocr_invalid_output": "The former OCR engine returned invalid regions.",
    "gateway_not_configured": (
        "External AI processing is not configured. Ask the operator to "
        "configure its credentials and supported models."
    ),
    "external_processing_not_approved": (
        "This run used an older external processing policy. "
        "Start another run with the current settings."
    ),
    "external_processing_disabled": (
        "External services are disabled for this case or installation."
    ),
    "gateway_transcription_not_configured": (
        "External transcription is unavailable. Ask the operator to configure "
        "Workers AI for recordings."
    ),
    "gateway_authentication": (
        "External AI authorization failed. Ask the operator to check its "
        "credentials before retrying."
    ),
    "gateway_quota": (
        "The external AI service has no available quota. Ask the operator to "
        "review its account limits."
    ),
    "gateway_case_limit": (
        "This run stopped at the former daily AI request limit. "
        "Start another run if external services are available."
    ),
    "gateway_rate_limit": (
        "The external AI service is busy. Wait before starting another run."
    ),
    "gateway_unavailable": (
        "The external AI service could not be reached within the allowed "
        "time. Try another run later."
    ),
    "gateway_provider_failure": (
        "The external AI service could not complete this request. Try another "
        "run after checking its availability."
    ),
    "gateway_invalid_response": (
        "The returned AI output did not pass validation. No unvalidated "
        "result was published."
    ),
    "gateway_incomplete_response": (
        "The external AI response was incomplete. No result was published. "
        "Choose a smaller selection before starting another run."
    ),
    "gateway_refused": (
        "The external AI service declined this analysis. No result was published."
    ),
    "gateway_input_limit": (
        "The selected content exceeds the configured AI request limit. Choose "
        "a smaller source selection."
    ),
    "gateway_output_limit": (
        "The AI response exceeded the allowed size. Choose a smaller source selection."
    ),
    "geocoder_not_configured": (
        "Geographic lookup is not configured. Ask the operator to configure a "
        "supported lookup service and its attribution."
    ),
    "geocoder_unavailable": (
        "The geographic lookup service is unavailable. Try another run later."
    ),
    "map_context_not_configured": (
        "Map context is not configured. Ask the operator to configure its "
        "reference service and attribution. Local grouping remains available."
    ),
    "map_context_history_unavailable": (
        "The configured map source does not support the requested historical "
        "snapshot. Choose a supported date; current data was not substituted."
    ),
    "map_context_invalid_reference_time": (
        "Choose a valid map snapshot with a timezone, no later than now."
    ),
    "map_context_unavailable": (
        "The map reference service is unavailable. Completed reference lookups "
        "remain retained; start another run later for the unavailable areas."
    ),
    "map_context_rate_limited": (
        "The map reference service is busy. Wait before starting another run."
    ),
    "map_context_authentication": (
        "Map reference authorization failed. Ask the operator to check its service."
    ),
    "source_changed": (
        "A selected source differs from the retained processing input. Review "
        "the source and start a new selection."
    ),
    "unsupported_droid_report": (
        "Check the UTF-8 DROID CSV. Use one row per file, the default columns, "
        "up to four candidates per file and 128 rows. No comparison was saved."
    ),
    "input_limit": "A selected file exceeds the size limit for this check.",
    "order_review_limit": (
        "For app order history, select up to eight documents totaling 16 MiB or less."
    ),
    "order_review_rate_limit": ("Too many app order checks. Try again in a minute."),
    "reference_review_rate_limit": "Too many reference checks. Try again in a minute.",
    "original_review_rate_limit": "Too many original checks. Try again in a minute.",
    "preview_busy": "Original verification is busy. Try again shortly.",
    "audio_duration_limit": "A recording exceeds the duration limit for this check.",
    "writing_evidence_changed": (
        "Case evidence changed while this result was being verified."
    ),
    "wording_time_limit": (
        "Wording comparison reached its time limit. Choose fewer or shorter sources."
    ),
    "source_material_limit": (
        "The retained material exceeds this analysis's input limit. "
        "Choose fewer or shorter sources and start a new run."
    ),
    "source_unavailable": (
        "A selected original or exact extraction version cannot be read. "
        "Review its availability before retrying."
    ),
    "source_archived": (
        "A selected source was archived. Start a new analysis with active evidence."
    ),
    "chat_archive_scope_retired": "Ask a new question to use active evidence.",
    "chat_review_scope_retired": (
        "This review did not apply the requested filters. Ask the question again."
    ),
    "chat_review_intent_required": (
        "This review lacks a confirmed scope. To request a full evidence review, "
        "ask again with “Full review:” before the question."
    ),
    "chat_literal_review_retired": (
        "This review used earlier literal matching rules. Ask the question again."
    ),
    "sighting_plate_uncertain": (
        "An earlier plate reading is uncertain. Check the original and run "
        "Find vehicle plates again before creating a new sighting group."
    ),
    "sighting_comparison_superseded": (
        "A newer result replaced a selected comparison. Review the current "
        "evidence and start a new sighting group."
    ),
    "sighting_proposal_superseded": "A newer run replaced this sighting proposal.",
    "access_removed": (
        "The requesting account no longer has permission to process these "
        "sources. A current owner or editor can start a new run."
    ),
    "unsupported_bagit_delivery": (
        "This ZIP or its BagIt manifests are malformed or unsupported. Check the "
        "paths, UTF-8 declaration and SHA-256 lists. No receipt was saved."
    ),
    "processing_version_unavailable": (
        "The queued method version is no longer available. Start a new run to "
        "record the current method."
    ),
    "geocode_review_required": (
        "Choose Use this estimate on the address lookup result before using "
        "it for spatial analysis."
    ),
}


def error_message(code):
    return ERROR_MESSAGES.get(
        code,
        "The selected inputs or processing service could not complete "
        "within the supported bounds.",
    )
