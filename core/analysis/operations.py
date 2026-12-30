"""Explicit supported operations; implementations live with their domain."""

from collections.abc import Callable
from dataclasses import dataclass

from django.core.exceptions import ValidationError

from audio.analysis import ai as audio_ai
from audio.analysis import comparison as audio_comparison
from audio.analysis import metadata as audio_metadata
from audio.analysis.recordings import compare_recordings
from core.analysis.sightings import build_sighting_group
from core.analysis.source_dependence import MAX_ORIGINALS, compare_sources
from core.evidence.types import COMMUNICATION_KINDS as COMMUNICATIONS
from core.evidence.types import KINDS
from core.evidence.types import LOCATION_KINDS as LOCATIONS
from document.analysis import attachments, droid, exhibits, references, travel
from document.analysis import comparison as pdf_comparison
from document.analysis import deterministic as documents
from document.analysis.bagit import VERSION as BAGIT_VERSION
from document.analysis.bagit import verify as verify_delivery
from geo.analysis.deterministic import journey_claims, locations, movement
from geo.analysis.external import geocoding, geographic_context
from image.analysis import ai as image_ai
from image.analysis import metadata as image_metadata
from image.analysis import similarity
from image.analysis.plates import plate_ocr
from image.analysis.qr import qr_codes
from phone.analysis import ai as phone_ai
from phone.analysis import workflows as phone_workflows
from phone.analysis.deterministic import conversations, imessage
from phone.analysis.message_leads import MAX_CHARACTERS as LEAD_CHARACTERS
from phone.analysis.message_leads import detect_message_leads
from phone.analysis.screenshot_messages import OPERATION as SCREENSHOT_MESSAGES
from phone.analysis.screenshot_messages import read_screenshots
from socialmedia import event_notices
from socialmedia.event_parser import MAX_CHARACTERS as NOTICE_CHARACTERS
from text.analysis import ai as text_ai
from text.analysis import deterministic as text
from text.analysis import passages
from text.analysis import workflows as text_workflows
from text.analysis.claim_comparison import COMPARISON_KINDS, compare_claim
from text.analysis.claim_comparison import MAX_CHARACTERS as CLAIM_CHARACTERS
from text.analysis.contact_search import OPERATION as CONTACT_SEARCH
from text.analysis.contact_search import analyze_contact_search
from text.analysis.full_writing_search import OPERATION as FULL_WRITING_SEARCH
from text.analysis.full_writing_search import analyze_full_writing_search
from text.analysis.pair_comparison import analyze_pair
from text.analysis.pair_methods import MAX_BUNDLE_DOCS, MAX_DOCUMENT_CHARS
from text.analysis.relationships import extract_relationships
from text.analysis.shared import MAX_TEXT_CHARS
from text.analysis.synthesis import MAX_CHARACTERS as SYNTHESIS_CHARACTERS
from text.analysis.synthesis import synthesize


@dataclass(frozen=True)
class Operation:
    label: str
    function: Callable
    kinds: tuple
    additional_on_evidence: bool = False
    version: str = "1"
    inference: str | None = None
    optional_inference: tuple[str, bool] | None = None
    geographic: tuple[str, str] | None = None
    authorize_worker: bool = False
    context_required: bool = False
    max_text_characters: int | None = None


TEXT = ("text", "text-message", "document", "image", "audio", "phone-call", "facetime")
TRANSCRIPTION_COMPARISON = "transcription_comparison"
PAIR_MESSAGE_OPERATIONS = frozenset(
    {"sessions", "comm_patterns", "session_summaries", "conversation_link"}
)
INPUT_GUIDANCE = {
    "source_dependence": (
        f"Choose 2–{MAX_ORIGINALS} different originals. Choose a saved extraction "
        "instead of the file to check both wording and file bytes. Wording checks "
        "need 8–5,000 words or numbers per source and up to 100,000 characters total. "
        "Inspect differences in either version. Search and comparison stay local."
    ),
    "copied_text": (
        "Choose at least two sources with eight or more words or numbers each. "
        "Each source can have up to 5,000 words or numbers. "
        f"Compare up to {passages.MAX_SOURCES} sources and "
        f"{passages.MAX_CHARACTERS:,} characters in total."
    ),
    "colocation": (
        "Choose timed positions for at least two different people or vehicles."
    ),
    "travel_discrepancies": (
        "Choose at least two timed positions for the same person or vehicle."
    ),
    "qr_codes": (
        "Choose one JPEG or PNG. Check up to eight QR regions locally. "
        "Links stay as text. Small, damaged or blurred codes can be missed."
    ),
    "plate_ocr": (
        "Choose one JPEG or PNG. The model reads prepared crops of possible "
        "plates with one short, roughly horizontal Latin line. Check the "
        "original for missed plates, uncertain characters and false matches."
    ),
    "native_text": (
        "UTF-8 text, .eml email, or unencrypted PDF, up to 16 MiB. Cloudflare OCR "
        "can separately read PDF pages without a text layer. Inspect "
        "uncertain or skipped pages against the original. Office formats "
        "are unsupported. Select app order history and statement PDFs together "
        "to check for the same payment. App order reviews allow up to eight "
        "documents totaling 16 MiB or less."
    ),
    "email_attachments": (
        "Choose one nonempty document, image or audio file up to 4 MiB and "
        f"1–{attachments.MAX_EMAILS} .eml documents. Select up to 16 MiB in total. "
        "Only named, direct Base64 attachments are checked. The comparison stays local."
    ),
    "event_notices": (
        "Choose two public post excerpts, each containing one Event JSON-LD object "
        f"with a title. Use up to {NOTICE_CHARACTERS:,} characters in total. "
        "Record publication and collection times when adding each excerpt."
    ),
    "travel_history": (
        f"Choose 2–{travel.MAX_EMAILS} supplied .eml flight confirmations or updates, "
        "up to 16 MiB altogether. Each body must start with Flight itinerary and "
        "describe one numbered leg. Compare the wording with any supported "
        "FlightReservation markup in that body."
    ),
    "email_references": (
        "Choose up to 16 original .eml documents, 16 MiB together. Check exact "
        "Message-ID, In-Reply-To and References fields locally."
    ),
    "exhibit_inventory": (
        "Choose one PDF with native text, its IPED CSV and up to 16 documents, "
        "images or audio files. Use at most 16 MiB together. The CSV can have "
        "up to 128 entries in English or Brazilian Portuguese and 256 KiB."
    ),
    "document_comparison": (
        "Choose one saved text extraction from each of two unencrypted PDFs. "
        f"Compare up to {passages.MAX_CHARACTERS:,} characters in total and up to "
        f"{pdf_comparison.MAX_TOKENS:,} words or numbers and "
        f"{pdf_comparison.MAX_PASSAGES} passages per PDF. Scans need separate review."
    ),
    "droid_report": (
        "Choose one DROID .csv document (one row per file, up to 128 rows and "
        f"512 KiB) and 1–{droid.MAX_ORIGINALS} other documents or images. "
        "Match locally by size and SHA-256 or SHA-512. Up to 16 MiB together."
    ),
    "image_metadata": (
        "JPEG or PNG originals, up to 16 MiB. Metadata describes source "
        "claims and is kept separate from supplied details."
    ),
    "image_similarity": (
        "Choose two JPEG or single-frame PNG originals, up to 16 MiB together. "
        "Only the primary picture of a multi-picture JPEG is compared."
    ),
    "bagit_receipt": (
        "Choose one self-contained BagIt 0.97 or 1.0 .zip document with UTF-8 "
        "SHA-256 manifests. Up to 16 MiB compressed, 32 MiB expanded and 256 entries. "
        "The check runs locally and never fetches missing files."
    ),
    "audio_metadata": (
        "Uncompressed 16-bit PCM WAV or AAC M4A, including retained call additions. "
        "Mono/stereo, 8–48 kHz, up to 30 minutes; original and decoded audio "
        "are each limited to 16 MiB."
    ),
    "ocr": (
        "JPEG and PNG images or scanned PDF pages, read by the vision model. "
        "Only prepared images are sent. Handwriting, mixed text, other languages "
        "and poor scans may have incomplete coverage. Inspect extracted text "
        "against the original."
    ),
    "geographic_context": (
        "Reported coordinates or selected address estimates. "
        "Address-only miTrail observations need a selected address estimate. "
        "Lookup sends bounded coordinate areas and the chosen map reference "
        "date to the configured service. Map features are contextual candidates."
    ),
    "transcription": (
        "English PCM WAV or AAC M4A, mono/stereo at 8–48 kHz, up to 45 minutes "
        "and 64 MiB per original. Larger decoded recordings use a mono "
        "copy at up to 16 kHz. Supplied transcripts remain separate. Review "
        "automatic text and coverage against the original."
    ),
    "recording_comparison": (
        "Choose two recordings to check for an exact copy, or two saved "
        "transcripts of one recording to compare wording at matching times. "
        "Supplied transcripts have no verified timing."
    ),
    "sessions": (
        "Retained text messages, grouped by reported participants and message "
        "times. Session boundaries are inferred and can be adjusted."
    ),
    "comm_patterns": (
        "Retained text messages with reported participants and message times. "
        "Open Case overview → Reports → Call patterns for call counts and durations."
    ),
    "session_summaries": (
        "Retained text messages, summarized in inferred session groups. For "
        "call transcripts, choose Inspect keywords and topics with a "
        "source-cited topic summary."
    ),
    "pair_authorship": (
        "Choose one to eight originals for each sample, up to 6,000 characters each. "
        "Assign every selected text or message to one side. The local comparison "
        "reports measurements, similarities and differences in the writing."
    ),
    "claim_comparison": (
        "Choose a message or call transcript containing the claim and one to "
        "five other text sources. Scans, documents and recordings need retained "
        "text extraction or a transcript."
    ),
}

OPERATIONS = {
    FULL_WRITING_SEARCH: Operation(
        "Find similar writers",
        analyze_full_writing_search,
        ("text-message", "text", "document", "image"),
        version="4",
        context_required=True,
    ),
    CONTACT_SEARCH: Operation(
        "Find similar writers",
        analyze_contact_search,
        ("text-message",),
        version="2",
        context_required=True,
    ),
    "sighting_group": Operation(
        "Sighting group", build_sighting_group, tuple(KINDS), context_required=True
    ),
    "question_synthesis": Operation(
        "Answer a question from selected material",
        synthesize,
        (*TEXT, *LOCATIONS),
        inference="text",
        context_required=True,
        max_text_characters=SYNTHESIS_CHARACTERS,
    ),
    "claim_comparison": Operation(
        "Compare a claim",
        compare_claim,
        COMPARISON_KINDS,
        version="3",
        inference="text",
        context_required=True,
        max_text_characters=CLAIM_CHARACTERS,
    ),
    "message_leads": Operation(
        "Find message leads",
        detect_message_leads,
        ("text-message",),
        inference="text",
        max_text_characters=LEAD_CHARACTERS,
    ),
    "native_text": Operation(
        "Extract document text", documents.native_text, ("document",), version="8"
    ),
    "email_attachments": Operation(
        "Find a file in email attachments",
        attachments.compare,
        ("document", "image", "audio"),
        context_required=True,
    ),
    "event_notices": Operation(
        "Compare event notices",
        event_notices.compare,
        ("text",),
        context_required=True,
        max_text_characters=NOTICE_CHARACTERS,
    ),
    "travel_history": Operation(
        "Compare flight itineraries",
        travel.compare,
        ("document",),
        context_required=True,
    ),
    "email_references": Operation(
        "Check email references",
        references.email_references,
        ("document",),
        context_required=True,
    ),
    "exhibit_inventory": Operation(
        "Check report exhibits",
        exhibits.exhibit_inventory,
        ("document", "image", "audio"),
        context_required=True,
    ),
    "document_comparison": Operation(
        "Compare PDF text",
        pdf_comparison.compare,
        ("document",),
        context_required=True,
        max_text_characters=passages.MAX_CHARACTERS,
    ),
    "droid_report": Operation(
        "Check file formats against DROID",
        droid.compare,
        ("document", "image"),
        context_required=True,
    ),
    "image_metadata": Operation(
        "Inspect image metadata", image_metadata.image_metadata, ("image",), version="4"
    ),
    "image_similarity": Operation(
        "Compare two images",
        similarity.compare,
        ("image",),
        version="2",
        context_required=True,
    ),
    "bagit_receipt": Operation(
        "Check a BagIt delivery",
        verify_delivery,
        ("document",),
        version=BAGIT_VERSION,
        context_required=True,
    ),
    "audio_metadata": Operation(
        "Inspect audio metadata",
        audio_metadata.audio_metadata,
        ("audio", "phone-call", "facetime"),
        version="3",
    ),
    "ocr": Operation(
        "Read text in images",
        image_ai.ocr,
        ("image", "document"),
        version="7",
        inference="vision",
        authorize_worker=True,
    ),
    "qr_codes": Operation(
        "Read QR codes",
        qr_codes,
        ("image",),
        additional_on_evidence=True,
        version="2",
        context_required=True,
    ),
    "plate_ocr": Operation(
        "Find vehicle plates",
        plate_ocr,
        ("image",),
        additional_on_evidence=True,
        version="4",
        inference="vision",
        authorize_worker=True,
    ),
    "transcription": Operation(
        "Transcribe recordings",
        audio_ai.transcription,
        ("audio", "phone-call", "facetime"),
        additional_on_evidence=True,
        version="4",
        inference="transcription",
    ),
    TRANSCRIPTION_COMPARISON: Operation(
        "Compare transcription",
        audio_comparison.compare_transcription,
        ("audio", "phone-call", "facetime"),
        inference="transcription",
        context_required=True,
    ),
    "recording_comparison": Operation(
        "Compare recordings and transcripts",
        compare_recordings,
        ("audio", "phone-call", "facetime"),
        context_required=True,
    ),
    "entities": Operation(
        "Extract identifiers and dates",
        text.extract_entities,
        TEXT,
        version="6",
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "pair_authorship": Operation(
        "Compare two writing samples",
        analyze_pair,
        ("text", "text-message"),
        version="2",
        context_required=True,
        max_text_characters=2 * MAX_BUNDLE_DOCS * MAX_DOCUMENT_CHARS,
    ),
    "style_profiles": Operation(
        "Describe writing style",
        text.style_profile,
        ("text", "text-message"),
        version="3",
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "style_change": Operation(
        "Compare writing over time",
        text.style_changes,
        ("text", "text-message"),
        version="3",
        context_required=True,
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "source_dependence": Operation(
        "Check source independence",
        compare_sources,
        TEXT,
        version="2",
        context_required=True,
        max_text_characters=passages.MAX_CHARACTERS,
    ),
    "copied_text": Operation(
        "Find repeated wording",
        text.copied_text,
        TEXT,
        version="2",
        max_text_characters=passages.MAX_CHARACTERS,
    ),
    "text_topics": Operation(
        "Inspect keywords and topics",
        text_workflows.text_topics,
        TEXT,
        additional_on_evidence=True,
        version="3",
        inference="text",
        optional_inference=("include_summary", True),
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "narrative_relationships": Operation(
        "Suggest narrative relationships",
        extract_relationships,
        TEXT,
        inference="text",
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "content_events": Operation(
        "Suggest claims and commitments",
        text_ai.content_events,
        TEXT,
        additional_on_evidence=True,
        version="2",
        inference="text",
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "session_summaries": Operation(
        "Summarize message sessions",
        phone_ai.session_summaries,
        ("text-message",),
        additional_on_evidence=True,
        version="5",
        inference="text",
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "sessions": Operation(
        "Read inferred message sessions",
        conversations.conversation_sessions,
        ("text-message",),
        version="3",
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "comm_patterns": Operation(
        "Inspect message timing",
        conversations.interaction_patterns,
        ("text-message",),
        version="3",
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "conversation_link": Operation(
        "Compare exchanges across channels",
        phone_workflows.cross_channel_links,
        COMMUNICATIONS,
        version="3",
        inference="text",
        optional_inference=("semantic_links", False),
        max_text_characters=MAX_TEXT_CHARS,
    ),
    "imessage_import": Operation(
        "Import message CSV",
        imessage.prepare_import,
        ("document",),
        version="2",
        context_required=True,
    ),
    SCREENSHOT_MESSAGES: Operation(
        "Prepare screenshot message review",
        read_screenshots,
        ("image",),
        version="4",
        inference="vision",
        authorize_worker=True,
        context_required=True,
    ),
    "normalize_addresses": Operation(
        "Compare recorded addresses",
        locations.normalize_addresses,
        LOCATIONS,
    ),
    "location_quality": Operation(
        "Review observation quality", locations.location_quality, LOCATIONS, version="2"
    ),
    "spatial_groups": Operation(
        "Group nearby observations", locations.spatial_groups, LOCATIONS
    ),
    "geographic_context": Operation(
        "Look up geographic context",
        geographic_context.geographic_context,
        LOCATIONS,
        additional_on_evidence=True,
        geographic=("MAP_CONTEXT", "map_context"),
    ),
    "proximity": Operation(
        "Find observations in an area",
        locations.proximity,
        LOCATIONS,
        context_required=True,
    ),
    "candidate_visits": Operation(
        "Inspect candidate visits and frequent places",
        movement.candidate_visits,
        LOCATIONS,
    ),
    "candidate_trips": Operation(
        "Inspect candidate journeys and drives",
        movement.candidate_trips,
        LOCATIONS,
    ),
    "movement_routines": Operation(
        "Compare recurring movement patterns",
        movement.movement_routines,
        LOCATIONS,
    ),
    "colocation": Operation(
        "Compare possible co-location", locations.colocation, LOCATIONS, version="2"
    ),
    "travel_discrepancies": Operation(
        "Review unusual location transitions",
        movement.travel_discrepancies,
        LOCATIONS,
        version="3",
    ),
    "location_conflicts": Operation(
        "Compare reported location conflicts",
        locations.location_conflicts,
        LOCATIONS,
        context_required=True,
    ),
    "journey_claims": Operation(
        "Compare plans with locations",
        journey_claims.compare_plans,
        TEXT + LOCATIONS,
        context_required=True,
    ),
    "geocode_locations": Operation(
        "Look up geographic coordinates or addresses",
        geocoding.geocode_locations,
        LOCATIONS,
        version="2",
        additional_on_evidence=True,
        geographic=("GEOCODER", "geocode"),
    ),
}


CASE_OPERATIONS = {
    name: operation
    for name, operation in OPERATIONS.items()
    if name
    not in {
        CONTACT_SEARCH,
        FULL_WRITING_SEARCH,
        "question_synthesis",
        "message_leads",  # Automatic checks bind a focus and its case context.
        "imessage_import",
        "sighting_group",
        SCREENSHOT_MESSAGES,
        TRANSCRIPTION_COMPARISON,
    }
}


def get_operation(name):
    try:
        return OPERATIONS[name]
    except KeyError:
        raise ValidationError("Choose a supported analysis.") from None


OPERATION_GROUPS = {
    "What is in these files?": {
        "native_text": "Read document and email text with page or line references.",
        "email_attachments": (
            "Compare the file’s size and SHA-256 with attachments, even after a rename."
        ),
        "event_notices": "Check two listings for changes in time, venue or status.",
        "travel_history": (
            "Review changes and cancellations in supplied flight emails."
        ),
        "email_references": (
            "Find missing or conflicting message IDs across selected emails."
        ),
        "exhibit_inventory": (
            "Check a report’s exhibit labels against its IPED list and supplied files."
        ),
        "document_comparison": (
            "Choose two saved PDF text extractions to check wording and order "
            "against the original pages."
        ),
        "droid_report": (
            "Check whether a supplied format report helps explain a missing preview."
        ),
        "image_metadata": (
            "Compare decoded image properties with embedded metadata claims."
        ),
        "image_similarity": (
            "Check two originals locally for identical bytes or possible visual reuse."
        ),
        "bagit_receipt": (
            "Compare received files and covered metadata with their SHA-256 lists."
        ),
        "audio_metadata": (
            "Inspect recording properties and numerical signal intervals."
        ),
        "ocr": "Compare suggested text with the original image or scanned page.",
        "qr_codes": "Read exhibit labels beside their marked QR regions.",
        "plate_ocr": "Compare possible plate readings and their source regions.",
        "transcription": (
            "Read candidate speech with recording timestamps and coverage gaps."
        ),
        "recording_comparison": (
            "Check for an exact audio copy or replay disputed transcript passages."
        ),
    },
    "What does the writing show?": {
        "claim_comparison": (
            "Compare one quoted claim with selected case evidence and review "
            "supporting, conflicting and unresolved passages."
        ),
        "question_synthesis": (
            "Ask a question using a shared selection of text and findings."
        ),
        "narrative_relationships": "Follow relationships to their original passages.",
        "entities": "Find identifiers and dates with the exact wording they came from.",
        "style_profiles": "Inspect descriptive writing measurements and examples.",
        "style_change": "Compare two writing samples and their coverage.",
        "pair_authorship": "Examine whether two samples support common authorship.",
        "source_dependence": (
            "Check for matching files or passages before counting independent support."
        ),
        "copied_text": "Compare matching passages and their source positions.",
        "text_topics": (
            "Review frequent words and available source-cited topic suggestions."
        ),
        "content_events": (
            "Review model suggestions for claims and commitments with source "
            "quotations."
        ),
    },
    "How are these messages connected?": {
        "message_leads": (
            "Check a message for possible concealment or coordination and compare "
            "eligible direct accounts."
        ),
        "sessions": (
            "Read inferred message sessions with reported participants and event times."
        ),
        "comm_patterns": (
            "Compare recorded message counts, intervals and selected periods."
        ),
        "conversation_link": (
            "Compare exchanges across channels using reported timing and wording."
        ),
        "session_summaries": (
            "Review source-cited summaries of selected message sessions."
        ),
    },
    "Where and when did events happen?": {
        "journey_claims": (
            "Compare quoted plans or reported events with selected observations, "
            "visits, and possible trips."
        ),
        "normalize_addresses": (
            "Compare the recorded and normalized wording of addresses."
        ),
        "location_quality": (
            "Inspect missing positions, event times and differences between "
            "interpretations."
        ),
        "spatial_groups": "See candidate groups and the observations they contain.",
        "proximity": "See which observations fall near a selected point or area.",
        "candidate_visits": (
            "Compare candidate visits, observed spans and sampling gaps."
        ),
        "candidate_trips": "Inspect candidate journeys, observed endpoints and gaps.",
        "movement_routines": "Compare recurring directed journeys and sample coverage.",
        "colocation": "Compare nearby samples by distance and time difference.",
        "travel_discrepancies": "Review unusual transitions and gaps between samples.",
        "location_conflicts": (
            "Compare selected observations for the same reported event."
        ),
        "geocode_locations": (
            "Review candidate positions or addresses from the configured lookup."
        ),
        "geographic_context": "Inspect spatial relations and retained map references.",
    },
}
