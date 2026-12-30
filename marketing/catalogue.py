"""Public tool copy with inputs and setup tiers derived from registered operations."""

from core.analysis.execution import GEOGRAPHIC as GEOGRAPHIC_OPERATIONS
from core.analysis.execution import requires_inference
from core.analysis.operations import OPERATIONS
from core.evidence.types import (
    CALL_KINDS,
    COMMUNICATION_KINDS,
    FILE_KINDS,
    LOCATION_KINDS,
)
from core.parser_contract import (
    MAX_AUDIO_SECONDS,
    MAX_BYTES,
    MAX_TRANSCRIPTION_SECONDS,
    MAX_TRANSCRIPTION_SOURCE_BYTES,
)
from phone import call_history, instagram_parser
from socialmedia import telegram

MIB = 1024 * 1024

INCLUDED = "Included"
OPTIONAL_AI = "AI optional"
MODEL = "Requires AI setup"
GEOGRAPHIC = "Geographic setup"

CONVERSATION_WALKTHROUGH = (
    "Read the conversation",
    "marketing:investigation_communications",
)
LOCATION_WALKTHROUGH = (
    "Compare the two locations",
    "marketing:investigation_vehicle_location",
)
PUBLIC_SOURCES_WALKTHROUGH = (
    "Check the two bids",
    "marketing:investigation_osint",
)
CHRONOLOGY_WALKTHROUGH = (
    "Put the records in order",
    "marketing:investigation_incidents",
)

EVIDENCE_TYPES = (
    {
        "kind": "document",
        "label": "Document",
        "description": "Keep a source file and inspect text extracted from it.",
        "intake": (
            "Upload an original document, including a supported export for a "
            "separate import."
        ),
        "formats": (
            "Local extraction accepts UTF-8 text, individual EML emails and "
            "unencrypted PDFs. Limits are 16 MiB per source, 100 PDF pages and 2 "
            "MiB of extracted text. Scanned PDF pages need configured "
            "external OCR. Office formats can be retained but have no native text "
            "extractor."
        ),
    },
    {
        "kind": "image",
        "label": "Image",
        "description": (
            "Keep the original file, checksum and source details together."
        ),
        "intake": (
            "Upload an image. The file can be retained even when its format cannot "
            "be analysed."
        ),
        "formats": (
            "Analysis accepts JPEG and single-frame PNG, up to 16 MiB and 50 "
            "million pixels. Multi-picture JPEG coverage is limited to the primary "
            "image."
        ),
    },
    {
        "kind": "audio",
        "label": "Audio",
        "description": (
            "Keep an original recording and inspect its properties or a suggested "
            "transcript."
        ),
        "intake": "Upload the recording with its source attribution.",
        "formats": (
            "Use 16-bit PCM WAV or AAC in M4A, mono or stereo at 8–48 kHz. "
            f"Metadata checks accept up to {MAX_AUDIO_SECONDS // 60} minutes and "
            f"{MAX_BYTES // MIB} MiB each for the original and decoded audio. "
            "English transcription accepts originals up to "
            f"{MAX_TRANSCRIPTION_SECONDS // 60} minutes and "
            f"{MAX_TRANSCRIPTION_SOURCE_BYTES // MIB} MiB."
        ),
    },
    {
        "kind": "text",
        "label": "Text",
        "description": "Capture a passage and record where it came from.",
        "intake": (
            "Enter original text. Upload a document when exact file bytes matter."
        ),
        "formats": (
            "Text records preserve the entered wording. Original writing with "
            "adequate coverage can also support style comparisons."
        ),
    },
    {
        "kind": "text-message",
        "label": "Text message",
        "description": (
            "Keep a message’s wording, reported participants, and any supplied date "
            "or time."
        ),
        "intake": (
            "Add a message, import a supported conversation export, "
            "or review supported direct-chat screenshots."
        ),
        "formats": (
            "CSV imports accept supported iMessage and WhatsApp profiles. iMessage "
            "HTML can also retain supplied photos and stickers. Instagram JSON "
            "imports can include referenced photos and videos. Screenshot imports "
            "require a configured vision model."
        ),
    },
    {
        "kind": "phone-call",
        "label": "Phone call",
        "description": (
            "Record a reported call and keep its supplied transcript or recording "
            "separately."
        ),
        "intake": (
            "Add a call record or import a supported call-history CSV. Later "
            "transcript or audio additions keep their own source details."
        ),
        "formats": (
            "The call can have an unknown duration. Audio analysis accepts "
            "supported PCM WAV or AAC M4A. Text analysis needs supplied or "
            "previously transcribed speech."
        ),
    },
    {
        "kind": "facetime",
        "label": "FaceTime",
        "description": (
            "Keep the reported participants, time and duration of a FaceTime call."
        ),
        "intake": (
            "Add a FaceTime record or import a supported call-history CSV, "
            "then attach supplied audio or a transcript "
            "where available."
        ),
        "formats": (
            "Supported PCM WAV or AAC M4A audio can be analysed. Video processing "
            "is unavailable."
        ),
    },
    {
        "kind": "location",
        "label": "Location",
        "description": (
            "Record a reported address or coordinate pair, with an observation time "
            "when available."
        ),
        "intake": "Add an observation and its source details.",
        "formats": (
            "Use address text or WGS84 latitude and longitude. Looked-up positions "
            "stay separate from reported coordinates."
        ),
    },
    {
        "kind": "person-location",
        "label": "Person location",
        "description": "Attach a reported place to a selected person in the case.",
        "intake": (
            "Select the case person and add an address or position with its source."
        ),
        "formats": (
            "Use a reported address or WGS84 coordinates. Timing and position are "
            "needed for movement comparisons."
        ),
    },
    {
        "kind": "vehicle-location",
        "label": "Vehicle location",
        "description": "Keep a vehicle’s reported place, time and source together.",
        "intake": (
            "Select a case vehicle or review and publish an Asset Location CSV."
        ),
        "formats": (
            "Use a reported address or WGS84 coordinates. The supported CSV also "
            "retains source-provided speed, heading, receipt time and row "
            "references when available."
        ),
    },
)

ANALYSES = {
    "native_text": {
        "label": "Read PDF pages and email text",
        "description": (
            "Extract text from a document and jump back to its original page or line."
        ),
        "example": (
            "Page 2 of Safety hold notice.pdf reads “Bay 4 remains closed until "
            "Safety signs the release.” Open the cited page to check the reopening "
            "condition."
        ),
        "setup": (
            "Included. Use UTF-8 text, an individual EML email, or an unencrypted PDF."
        ),
        "limit": (
            "OCR for scanned pages needs a configured vision model. On a PDF with "
            "columns, the extracted reading order can differ from the page."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "email_attachments": {
        "label": "Find a file in email attachments",
        "description": (
            "Check which emails contain a file with the same size and SHA-256. "
            "Open the cited part even when several attachments share a name."
        ),
        "example": (
            "The receipt also appears as scan-7.csv. A second file called "
            "receipt.csv has a different amount and fails the comparison."
        ),
        "setup": "Included. Choose one file and up to eight individual EML documents.",
        "limit": (
            "Only named, direct Base64 attachments up to 4 MiB qualify. "
            "A match cannot establish who wrote or copied the file."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "event_notices": {
        "label": "Compare event notices",
        "description": (
            "Check a listing against a later announcement. Follow each time, venue "
            "and status back to the supplied record."
        ),
        "example": (
            "A Friday program still appears online. The venue’s Saturday update "
            "quotes the old start and lists a new hall."
        ),
        "setup": "Included. Save two Event JSON-LD objects as public post excerpts.",
        "limit": (
            "Missing publication dates can leave the order unresolved. "
            "A listing alone cannot establish a booking or attendance."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "travel_history": {
        "label": "Compare flight itineraries",
        "description": (
            "Read a confirmation, an amendment and a cancellation together. "
            "Check each reported departure against the original email."
        ),
        "example": (
            "An airline moves an evening departure. The message still embeds "
            "the earlier time and the return leg is missing."
        ),
        "setup": "Included. Choose two to eight EML documents in the supported layout.",
        "limit": (
            "Supports one labeled flight layout. Review traveler names separately. "
            "An itinerary alone cannot show who boarded."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "email_references": {
        "label": "Check email references",
        "description": (
            "See which replies point to the same missing email. Inspect each "
            "header and every original that claims the referenced ID."
        ),
        "example": (
            "Two replies name a message missing from the export. Add the next "
            "export to check again while keeping the earlier result."
        ),
        "setup": "Included. Choose up to 16 individual EML documents.",
        "limit": (
            "Only explicit, supported header IDs count. A missing ID cannot "
            "establish deletion or reveal what an earlier email said."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "exhibit_inventory": {
        "label": "Check report exhibits",
        "description": (
            "Compare exhibit labels on PDF pages with a confirmed IPED list. "
            "Check the listed files against retained originals."
        ),
        "example": (
            "Page 3 cites Exhibit B. The list names A and C. Open the page "
            "and review the inventory before recording the gap."
        ),
        "setup": (
            "Included. Choose a PDF and its English or Brazilian Portuguese IPED CSV."
        ),
        "limit": (
            "Scans and ambiguous labels need review. A legacy digest can suggest "
            "a match. Only supplied files can be compared byte for byte."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "document_comparison": {
        "label": "Compare PDF text",
        "description": (
            "Check shared, changed and reordered wording side by side. "
            "Open each passage on its original page."
        ),
        "example": (
            "One notice says Bay 4 opens at 8 and the other says 9. "
            "Compare the times separately from the shared safety instructions."
        ),
        "setup": "Included. Choose saved text from two unencrypted PDFs.",
        "limit": (
            "The comparison uses native text. Scans can leave gaps and page "
            "layout can affect reading order. Revision order remains unknown."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "droid_report": {
        "label": "Check file formats against DROID",
        "description": (
            "Compare a supplier’s format identifications with the checks "
            "Pandect makes before showing a preview."
        ),
        "example": (
            "A scan named .jpg has no preview. Its bytes match a DROID row "
            "reporting TIFF, a format the image preview cannot show."
        ),
        "setup": "Included for one supplied DROID CSV and up to eight originals.",
        "limit": (
            "The size and a labelled SHA-256 or SHA-512 must match uniquely. "
            "A mismatch cannot show intent or whether a file is safe."
        ),
    },
    "image_metadata": {
        "label": "Inspect an image’s recorded details",
        "description": (
            "Compare an image’s decoded dimensions with the time, location, camera "
            "and software details embedded in the file."
        ),
        "example": (
            "A Bay 4 barrier photo was collected at 10:20 a.m. Its image metadata "
            "gives no capture time. Check the finding before using the photo to "
            "date the closure."
        ),
        "setup": "Included for supported JPEG and single-frame PNG files.",
        "limit": (
            "Camera tags can be edited or absent. A time without an offset can be "
            "hard to line up with records from another timezone."
        ),
        "walkthrough": CHRONOLOGY_WALKTHROUGH,
    },
    "image_similarity": {
        "label": "Compare two images",
        "description": (
            "Check for identical file bytes or review a possible crop, resize or "
            "recompressed copy beside the two originals."
        ),
        "example": (
            "A listing shows part of a delivery photo. Open both images and "
            "inspect the points that line up around the loading bay."
        ),
        "setup": "Included for two JPEG or single-frame PNG files up to 16 MiB total.",
        "limit": (
            "Shared designs can match and small crops can be missed. Similarity "
            "cannot establish origin or alteration."
        ),
    },
    "bagit_receipt": {
        "label": "Check a BagIt delivery",
        "description": (
            "Compare each received file with the supplier’s SHA-256 list. "
            "Keep a separate receipt for each acquisition."
        ),
        "example": (
            "The supplier lists 124 files and sends 123. See which file is "
            "missing and whether the received files match their checksums."
        ),
        "setup": "Included for a self-contained BagIt ZIP up to 16 MiB.",
        "limit": (
            "A match cannot authenticate the sender or show whether the supplier "
            "listed everything requested. Only listed metadata is compared."
        ),
    },
    "audio_metadata": {
        "label": "Inspect a recording",
        "description": (
            "Read the recording’s duration, format, sample rate and channels, and "
            "inspect intervals with unusual sample values."
        ),
        "example": (
            "A tenant checking when they reported a flood has a two-minute call "
            "entry and an attached recording that runs 18 seconds. Check which "
            "portion of the report the case actually contains."
        ),
        "setup": "Included for supported WAV or M4A files and retained call audio.",
        "limit": (
            "The recording measures the supplied audio. Its sample levels cannot "
            "explain a difference from the logged call duration."
        ),
    },
    "ocr": {
        "label": "Read printed text in images and scans",
        "description": (
            "Review candidate printed-English text beside its source image or "
            "scanned PDF page."
        ),
        "example": (
            "A scanned delivery receipt may identify where a missing pallet was "
            "unloaded. The AI reads “Dock 18”. Inspect the scan to check whether "
            "the last digit is an 8 or a 3."
        ),
        "setup": (
            "Requires a configured vision model. Supports JPEG, PNG "
            "and scanned PDF pages."
        ),
        "limit": (
            "Characters can be misread. The result cites the source image or page, "
            "and records omitted pages."
        ),
    },
    "qr_codes": {
        "label": "Read QR codes",
        "description": "Read a QR label locally beside its marked region.",
        "example": (
            "A photograph shows an exhibit tag with no printed number. Compare "
            "the decoded tag with the inventory entry."
        ),
        "setup": "Choose one JPEG or single-frame PNG. No AI setup is needed.",
        "limit": (
            "Checks up to eight QR regions. Small or damaged codes may be missed. "
            "Links stay as text."
        ),
    },
    "plate_ocr": {
        "label": "Read a possible vehicle plate",
        "description": (
            "Inspect possible plate regions, their cropped images and suggested "
            "characters."
        ),
        "example": (
            "A yard camera still may show the van involved in a gate strike. The "
            "AI suggests “HBR 204”. Open the plate crop and check whether the "
            "third letter could be a P."
        ),
        "setup": ("Requires a configured vision model and one supported JPEG or PNG."),
        "limit": (
            "Angle, blur and plate layout affect detection. A reading alone cannot "
            "identify an owner or driver."
        ),
    },
    "transcription": {
        "label": "Transcribe a recording",
        "description": (
            "Review suggested English speech at the relevant point in a recording "
            "and see which intervals were covered. Compare selected passages against "
            "the words you hear in the original."
        ),
        "example": (
            "In a voicemail about a burst pipe, the AI suggests “water is coming "
            "through the ceiling” at 00:06–00:09. Replay those seconds before "
            "quoting what the caller reported."
        ),
        "setup": (
            "Requires a configured transcription model and supported English WAV "
            "or M4A audio."
        ),
        "limit": (
            "The recording can contain gaps or indistinct speech. Speaker identity "
            "remains unknown."
        ),
    },
    "recording_comparison": {
        "label": "Compare recordings and transcripts",
        "description": (
            "Check whether two recordings are exact copies or replay an interval "
            "where two saved transcripts give different wording."
        ),
        "example": (
            "Two transcripts of a tenant’s voicemail disagree on “Tuesday” and "
            "“Thursday”. Listen to the disputed seconds before dating the report."
        ),
        "setup": (
            "Included for two audio files, including call recordings, or two "
            "saved transcripts of the same recording."
        ),
        "limit": (
            "Different file bytes leave excerpt reuse unresolved. Wording "
            "comparisons require matching, unambiguous segment times."
        ),
    },
    "narrative_relationships": {
        "label": "Review relationships described in text",
        "description": (
            "Find possible links that a source reports, denies or qualifies, with "
            "the original quotation attached."
        ),
        "example": (
            "A warehouse incident report reads “The driver says the night foreman "
            "took the damaged pallet.” Review the AI’s suggested transfer and "
            "check who actually made the claim."
        ),
        "setup": (
            "Requires a configured text model and original text or a saved "
            "extraction or transcript."
        ),
        "limit": (
            "Check the speaker and the qualification. A quoted allegation or denial "
            "leaves the underlying event open."
        ),
    },
    "entities": {
        "label": "Find identifiers, dates and amounts",
        "description": (
            "Find explicit items such as email addresses, dates, quoted amounts and "
            "coordinates. Inspect each match in its original wording."
        ),
        "example": (
            "Two bids for flood-pump replacement list “bids@tideworks.example”. "
            "Open both matches and read the surrounding lines to check what role "
            "each bidder says the address serves."
        ),
        "setup": (
            "Included for usable original text and saved extractions or transcripts."
        ),
        "limit": (
            "A shared identifier leaves ownership open. A currency symbol alone can "
            "leave the currency ambiguous."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "style_profiles": {
        "label": "Describe a writing sample",
        "description": (
            "Measure word use, punctuation, greetings and sentence length in "
            "selected original writing."
        ),
        "example": (
            "Several disputed supplier messages use “per our agreement”. Open the "
            "repeated phrase in the selected messages and check whether it appears "
            "in a shared template."
        ),
        "setup": (
            "Included. Select original writing with enough usable words and supply "
            "its language and context."
        ),
        "limit": (
            "Quotations, shared accounts and writing for different audiences can "
            "affect the measurements. Authorship remains open."
        ),
    },
    "full_writing_search": {
        "label": "Find similar writers",
        "description": (
            "Compare a pasted sample or one writer’s original messages and passages "
            "with attributed writing from across the case. Inspect the closest styles "
            "and their sources."
        ),
        "example": (
            "An unfamiliar number sent new collection instructions for a missing "
            "shipment. Compare those messages with earlier correspondence and "
            "open the originals behind the closest results."
        ),
        "setup": (
            "Included. Paste the sample or choose one writer’s originals. The case "
            "needs independent attributed writing for comparison. The report keeps "
            "pasted text for authorized case members."
        ),
        "limit": (
            "Similar punctuation and word use can occur by chance. The actual "
            "writer may be absent, and the search can return no clear match."
        ),
    },
    "contact_writing_search": {
        "label": "Review a saved contact writing search",
        "description": (
            "Open an earlier comparison of a contact’s outgoing messages and "
            "inspect the original writing behind the results."
        ),
        "example": (
            "Reopen a saved investigation of messages from an unfamiliar number. "
            "Check the original messages and recorded reference coverage."
        ),
        "setup": "Included for earlier saved contact writing reports.",
        "limit": "The result reflects the original report’s writing selection.",
    },
    "pair_authorship": {
        "label": "Compare two writing samples",
        "description": (
            "Compare original texts or message collections using character patterns, "
            "predictive compression and observable writing habits. Read the examples "
            "behind similarities and differences."
        ),
        "example": (
            "Two sets of delivery instructions use similar wording. Compare their "
            "contractions across separate messages and look for a shared template."
        ),
        "setup": "Included. Choose two groups of original writing in the case.",
        "limit": (
            "Sparse or copied writing limits interpretation. Case comparisons have "
            "no population-calibrated authorship probability."
        ),
    },
    "style_change": {
        "label": "Compare writing across periods",
        "description": (
            "Compare two groups of original writing and inspect the passages behind "
            "differences in word use or punctuation."
        ),
        "example": (
            "Invoices began arriving from a new account. The selected supplier "
            "messages after the change use shorter sentences. Check the samples "
            "and compare messages sent for the same purpose."
        ),
        "setup": (
            "Included. Choose two disjoint groups of original text or messages with "
            "comparable context and timing."
        ),
        "limit": (
            "Differences in topic or sample size may explain a change. The "
            "comparison cannot identify a new writer."
        ),
    },
    "copied_text": {
        "label": "Find repeated wording",
        "description": (
            "Find passages that appear in two or more sources and compare the "
            "original spans."
        ),
        "example": (
            "Two bids contain “Temporary pumping will be billed separately for "
            "each night of work.” Open the matching passages and check "
            "whether the tender documents supplied that wording."
        ),
        "setup": (
            "Included. Select multiple sources with usable original or previously "
            "extracted text."
        ),
        "limit": (
            "Standard wording and quotations can create matches. The texts alone "
            "leave the direction of copying open."
        ),
    },
    "source_dependence": {
        "label": "Check source independence",
        "description": (
            "Compare file checksums and shared passages. Record whether two "
            "accounts draw on the same source and explain your decision."
        ),
        "example": (
            "Two reports say “Bay 4 remains closed until Safety signs the release.” "
            "Check whether both quote the same hold notice before counting them "
            "as separate accounts."
        ),
        "setup": (
            "Included. Choose two to eight originals. Select a saved text "
            "extraction to check both the file and its wording."
        ),
        "limit": (
            "A standard template can explain shared wording. A missing match "
            "leaves independence unresolved."
        ),
    },
    "text_topics": {
        "label": "Count keywords and review topics",
        "description": (
            "See which words recur. An optional AI summary suggests topics with "
            "quotations from the selected material."
        ),
        "example": (
            "“Pressure” recurs in maintenance messages before a pipe failed. An "
            "optional AI suggestion groups the reports under pressure fluctuations "
            "and quotes the messages behind that theme."
        ),
        "setup": (
            "Keyword counts are included. Topic suggestions and summaries require a "
            "configured text model."
        ),
        "limit": (
            "Counts cover the selection. Common-word filtering is designed for "
            "English, and any suggested theme needs review."
        ),
    },
    "content_events": {
        "label": "Find reported plans and cancellations",
        "description": (
            "Review suggested claims, questions, commitments and cancellations with "
            "the speaker’s words attached."
        ),
        "example": (
            "A dispatcher writes “Cancel the Bay 4 assignment until we have the "
            "release.” The AI suggests a cancellation request and links to the "
            "message."
        ),
        "setup": (
            "Requires a configured text model and usable original text, "
            "extraction or transcript."
        ),
        "limit": (
            "A request to cancel leaves open whether dispatch changed the assignment."
        ),
    },
    "message_leads": {
        "label": "Find message leads",
        "description": (
            "Review possible conflicts between two direct accounts or a request "
            "for secrecy in a direct message or group. Open the cited wording."
        ),
        "example": (
            "One sender gives two people different locations for the same pickup. "
            "The finding links both accounts for review."
        ),
        "setup": (
            "Enable automatic message leads in Case settings. Checks use a configured "
            "text model and retained messages."
        ),
        "limit": (
            "Only direct messages to two known individual recipients qualify for "
            "a conflict. A request to switch to a call can have many explanations."
        ),
    },
    "claim_comparison": {
        "label": "Compare a quoted claim with other sources",
        "description": (
            "Select a statement and review passages that may support it, conflict "
            "with it or leave it unresolved."
        ),
        "example": (
            "A message says a missing shipment was signed for by the customer. A "
            "dispatch email says the driver returned it to the depot. Review the "
            "possible conflict against the shipment number and date."
        ),
        "setup": (
            "Requires a configured text model. Select a quote in a message or "
            "call transcript and one to five other usable text sources."
        ),
        "limit": (
            "Different dates or dependent sources can explain an apparent conflict. "
            "The suggested comparison needs review."
        ),
    },
    "sessions": {
        "label": "Group messages into sessions",
        "description": (
            "Group direct messages by reported participants and timing. Inspect the "
            "messages and reasons at every inferred boundary."
        ),
        "example": (
            "At a 60-minute gap setting, Sam’s 7:12 p.m. request to use Bay 4 and "
            "Jo’s 7:18 p.m. reply appear in the same inferred session. Open both "
            "messages before reading the reply as approval."
        ),
        "setup": (
            "Included for direct text messages. Choose the gap and inspect the "
            "source times and available reply references."
        ),
        "limit": (
            "A pause can split an ongoing exchange. Missing messages can change "
            "where a session appears to begin."
        ),
    },
    "comm_patterns": {
        "label": "Inspect message timing",
        "description": (
            "Compare message counts, speaker changes and intervals between "
            "consecutive messages from different reported senders."
        ),
        "example": (
            "Before a crew was due at Bay 4, Sam asked about access at 7:12 p.m. "
            "Toronto time and Jo replied at 7:18. The report shows six minutes "
            "between the recorded messages."
        ),
        "setup": (
            "Included for direct messages with participant and timing information."
        ),
        "limit": (
            "An elapsed interval cannot establish when a message was read or "
            "whether the second message answered the first."
        ),
        "walkthrough": CONVERSATION_WALKTHROUGH,
    },
    "conversation_link": {
        "label": "Compare messages and calls",
        "description": (
            "Find messages and calls close together in time. Optionally compare "
            "their wording for a possible connection."
        ),
        "example": (
            "The tenant’s message reporting water in the ceiling came four minutes "
            "before a call to the property manager. Open both records to check "
            "which contact the file documents first."
        ),
        "setup": (
            "Timing and shared-word comparisons run locally. Suggestions about a "
            "specific connection need retained text and a configured model."
        ),
        "limit": (
            "A short interval cannot establish what the call was about. Any AI "
            "suggestion of a shared subject needs review."
        ),
    },
    "session_summaries": {
        "label": "Summarize a message session",
        "description": (
            "Read a suggested summary with links to the messages it used and see "
            "which parts of the session were covered."
        ),
        "example": (
            "The AI suggests that Sam asked to use Bay 4 on Friday and Jo made "
            "access conditional on a signed release. Check Messages.csv, rows 5 "
            "and 9, before quoting the exchange."
        ),
        "setup": (
            "Requires a configured text model and selected direct messages "
            "grouped into a session."
        ),
        "limit": (
            "Missing passages and skipped ranges limit the summary. The cited words "
            "give the reader a way to check it."
        ),
    },
    "normalize_addresses": {
        "label": "Compare address wording",
        "description": (
            "Compare recorded addresses side by side with a consistent form of "
            "their spelling and spacing."
        ),
        "example": (
            "A missing pallet’s dispatch and delivery records say “14 Dock St” "
            "and “14 Dock Street”. Both produce the same comparison key. Check "
            "the originals for a unit number or loading entrance."
        ),
        "setup": (
            "Included for observations with address text. This comparison runs locally."
        ),
        "limit": (
            "Similar wording can refer to different places. Unit numbers and the "
            "original spelling remain visible."
        ),
    },
    "location_quality": {
        "label": "Check location records for gaps or errors",
        "description": (
            "Inspect missing fields, repeated rows, event times and delays between "
            "observation and receipt."
        ),
        "example": (
            "A fleet reviewer comparing a van log with a gate-strike report finds "
            "a location received at 08:10 UTC but observed at 08:12 UTC. Check the "
            "export’s clock settings before relying on either time."
        ),
        "setup": (
            "Included for retained location records. Available checks depend on the "
            "fields recorded."
        ),
        "limit": (
            "A missing time or position stays unknown. A repeated row may describe "
            "the same observation."
        ),
    },
    "spatial_groups": {
        "label": "Group nearby observations",
        "description": (
            "Use a distance you choose to group nearby positions and inspect the "
            "observations in each group."
        ),
        "example": (
            "Two van readings 40 m apart near a missing shipment’s warehouse form "
            "one group at a 100 m radius. Open both points to check which side of "
            "the access road each falls on."
        ),
        "setup": (
            "Included for recorded coordinates or address estimates you have "
            "explicitly selected."
        ),
        "limit": (
            "A nearby point may lie across a road, wall or property boundary. The "
            "grouping cannot establish a visit."
        ),
    },
    "sighting_group": {
        "label": "Review a possible sighting",
        "description": (
            "Bring direct links around an image or location into one group and "
            "attach supporting or contrary evidence."
        ),
        "example": (
            "A gate-strike still has a saved plate match for a service van. Put it "
            "in a sighting group beside a guard’s statement that the plate ended "
            "in 240. Keep both sources available for review."
        ),
        "setup": (
            "Included. Choose an image or location with an eligible existing plate "
            "match, spatial comparison or reported person or vehicle link."
        ),
        "limit": (
            "A saved group preserves the selected connections and their sources. "
            "Its interpretation still needs review."
        ),
    },
    "proximity": {
        "label": "Find observations inside an area",
        "description": (
            "See which sampled positions fall inside a circle or polygon and which "
            "lie near the boundary."
        ),
        "example": (
            "Draw the yard boundary to check a van’s location during a gate "
            "strike. One reading falls just inside the boundary. Review the "
            "position and its uncertainty alongside the yard log."
        ),
        "setup": (
            "Included. Supply a centre and radius or a polygon, and use recorded or "
            "explicitly selected coordinates."
        ),
        "limit": (
            "Boundary uncertainty and missing coordinates affect which records can "
            "be classified."
        ),
    },
    "candidate_visits": {
        "label": "Review possible stops and frequent places",
        "description": (
            "Find runs of nearby samples for a person or vehicle and inspect the "
            "observed time span and any sampling gaps."
        ),
        "example": (
            "The courier says a loading queue caused a late delivery. Three van "
            "readings near the yard from 08:00 to 08:10 UTC form a possible stop "
            "with a five-minute minimum span. Open the three samples."
        ),
        "setup": (
            "Included. Use timed coordinates linked to a subject and choose "
            "distance, duration and gap settings."
        ),
        "limit": (
            "The time span only covers the samples. Continuous presence and the "
            "purpose of the visit remain unknown."
        ),
    },
    "candidate_trips": {
        "label": "Inspect journeys in a selection of positions",
        "description": (
            "Look at possible journeys, endpoints and intervals within a selection "
            "of timed positions."
        ),
        "example": (
            "A fleet supervisor checking a disputed delivery sees three van "
            "readings from the depot to the customer’s industrial park. Inspect "
            "the endpoints and the longest interval without a reading."
        ),
        "setup": (
            "Included. Use timed coordinates for the same case person or vehicle "
            "and choose movement settings."
        ),
        "limit": (
            "Straight segments connect recorded points. The road taken between "
            "those points remains unknown."
        ),
    },
    "movement_routines": {
        "label": "Compare recurring journeys",
        "description": (
            "Compare how often selected journeys run between the same endpoints in "
            "the same direction. Inspect coverage in each period."
        ),
        "example": (
            "A contractor billed for repeated spoil removals from a job site. "
            "Three possible site-to-transfer-station trips appear in the first "
            "week and one in the second. Compare recording coverage for both weeks."
        ),
        "setup": (
            "Included. Select timed positions for one or more subjects and choose "
            "the periods to compare."
        ),
        "limit": (
            "Fewer observations can make a journey appear less frequent. Return "
            "trips count separately."
        ),
    },
    "colocation": {
        "label": "Compare nearby samples from different subjects",
        "description": (
            "Find pairs of observations linked to different people or vehicles "
            "within a chosen distance and time window."
        ),
        "example": (
            "Two vans were due to transfer a pallet at a freight yard. One pair "
            "of readings is 40 m and two minutes apart within the selected "
            "search window. Check the handover receipt for the transfer itself."
        ),
        "setup": (
            "Included. Use positioned, timed observations with at least two "
            "distinct case subjects."
        ),
        "limit": (
            "The two samples leave a meeting, shared journey and duration of "
            "presence unverified."
        ),
    },
    "travel_discrepancies": {
        "label": "Check unusual location changes",
        "description": (
            "Flag jumps between samples that exceed a screening threshold, share a "
            "timestamp or leave a large unsupported gap."
        ),
        "example": (
            "A van was reported at a collision scene at 09:00 UTC. Two export "
            "rows put it 3 km apart at that same time. Follow the flagged jump "
            "back to both originals before placing the van at the scene."
        ),
        "setup": (
            "Included for timed positions linked to a subject. Choose the distance, "
            "time and speed thresholds."
        ),
        "limit": (
            "A clock, position or import error may explain a flag. The flag alone "
            "cannot establish how anyone travelled."
        ),
    },
    "location_conflicts": {
        "label": "Compare locations reported for one event",
        "description": (
            "Select records claimed to describe the same event and compare their "
            "reported times, places and subjects."
        ),
        "example": (
            "The driver recorded a pallet drop at the east gate. The customer’s "
            "incident report names the west entrance. Compare the two locations "
            "and recorded times for the disputed delivery."
        ),
        "setup": (
            "Included. Supply an event description and at least two observations."
        ),
        "limit": (
            "A difference matters only if the reports refer to the same event. Both "
            "original accounts remain available."
        ),
    },
    "journey_claims": {
        "label": "Compare a plan with location records",
        "description": (
            "Compare the exact words of a plan with selected location samples and "
            "inspect supporting or contrary observations."
        ),
        "example": (
            "Compare a dispatcher’s “Van due at the North gate at 08:24” with the "
            "08:24 Toronto-time reading at that gate. Open both sources before "
            "using the reading to place the crew."
        ),
        "setup": (
            "Included. Choose a quotation, interpret the subject, place and time, "
            "and select observations or samples from a saved trip."
        ),
        "limit": (
            "A matching observation supports the recorded place and time. The "
            "driver and events between samples remain unknown."
        ),
    },
    "geocode_locations": {
        "label": "Look up an address or position",
        "description": (
            "Look up possible coordinates for an address, or nearby addresses for a "
            "position. Inspect candidates before selecting an estimate."
        ),
        "example": (
            "The whereabouts of a missing pallet depend on which “14 Dock Street” "
            "the log means. The lookup returns two candidates. Compare their "
            "municipalities with the delivery paperwork before choosing one."
        ),
        "setup": (
            "Requires a configured Nominatim-compatible service. An external "
            "destination also requires external services on for the case."
        ),
        "limit": (
            "A selected position remains an estimate. Pandect keeps the originally "
            "reported address."
        ),
    },
    "geographic_context": {
        "label": "Inspect map features near an observation",
        "description": (
            "Look up nearby roads, buildings and venues with the map reference and "
            "date used for the lookup."
        ),
        "example": (
            "A van reading lands near a disputed delivery site. The lookup returns "
            "a warehouse and an adjacent service road. Open the dated map reference "
            "to see what places the location could refer to."
        ),
        "setup": (
            "Requires usable coordinates and a configured Overpass-compatible "
            "service. External providers require external services on for the case."
        ),
        "limit": (
            "Map coverage changes over time. A nearby mapped building leaves entry "
            "or occupancy unknown."
        ),
    },
}

REPORTS = {
    "calls": {
        "label": "Review call patterns",
        "description": (
            "Count recorded calls and inspect known durations, missing durations, "
            "participants and timing."
        ),
        "example": (
            "A tenant’s leak report lists two calls to building maintenance. One "
            "lasted two minutes and the other has no duration. The report counts "
            "two records and totals the known two minutes."
        ),
        "setup": (
            "Included for phone and FaceTime call records. Recordings and "
            "transcripts are optional."
        ),
        "limit": "A call record can leave who answered and what was said unknown.",
        "kinds": CALL_KINDS,
        "requirement": INCLUDED,
    },
    "vehicle-trips": {
        "label": "Review possible vehicle trips",
        "description": (
            "Review possible trips across a vehicle’s eligible history. Open the "
            "first and last observations and every contributing row."
        ),
        "example": (
            "The Bay 4 crew’s van log records Depot at 08:12 on row 18 and North "
            "gate at 08:24 on row 19, both Toronto time. Open both rows from the "
            "12-minute possible trip."
        ),
        "setup": (
            "Included for timed vehicle observations. Recorded addresses can form "
            "trips. Plotting an address needs a selected position estimate."
        ),
        "limit": (
            "The two endpoints leave the road taken, intervening stops and driver "
            "unknown."
        ),
        "walkthrough": LOCATION_WALKTHROUGH,
        "kinds": ("vehicle-location",),
        "requirement": INCLUDED,
    },
    "vehicle-coverage": {
        "label": "Check vehicle observation coverage",
        "description": (
            "See how many observations a vehicle has, where long intervals occur "
            "and whether receipt or duplicate-row issues affect coverage."
        ),
        "example": (
            "While checking a disputed pickup at 09:00 UTC, a reviewer finds the "
            "van readings jump from 08:24 to 10:24 UTC. The report identifies the "
            "two-hour gap covering the pickup time."
        ),
        "setup": (
            "Included for retained vehicle observations. A receipt delay needs both "
            "an observation time and a receipt time."
        ),
        "limit": (
            "An empty interval describes the available records. It cannot show "
            "whether the vehicle was stationary."
        ),
        "walkthrough": LOCATION_WALKTHROUGH,
        "kinds": ("vehicle-location",),
        "requirement": INCLUDED,
    },
    "vehicle-speed": {
        "label": "Review reported speed and heading",
        "description": (
            "Inspect source-provided speed and direction, including missing "
            "readings and changes in reported heading."
        ),
        "example": (
            "A fleet reviewer checking an alleged speeding incident finds a "
            "reading of 24 km/h near the yard. The next row, at the time of the "
            "report, has a dash in Speed. Its speed remains unknown."
        ),
        "setup": (
            "Included when the source records speed or heading. Imported Asset "
            "Location speeds use km/h."
        ),
        "limit": (
            "A blank speed differs from a measured zero. Sparse readings cannot "
            "establish speed between samples."
        ),
        "kinds": ("vehicle-location",),
        "requirement": INCLUDED,
    },
    "duplicates": {
        "label": "Find files with identical bytes",
        "description": (
            "Group retained files and call audio additions by their SHA-256 checksums."
        ),
        "example": (
            "A carrier and a retailer send differently named receipts for a "
            "disputed delivery. Their files have the same SHA-256 checksum. "
            "Check who supplied each before treating them as independent records."
        ),
        "setup": (
            "Included for original documents, images, recordings and retained call "
            "audio."
        ),
        "limit": (
            "A renamed byte-for-byte copy can match. A resaved or re-encoded "
            "version can have a different checksum."
        ),
        "kinds": (*FILE_KINDS, *CALL_KINDS),
        "requirement": INCLUDED,
    },
}

IMPORTS = {
    "imessage_import": {
        "label": "Import a message export",
        "description": (
            "Review a supported message CSV or iMessage HTML export and link each "
            "published message to its source entry."
        ),
        "example": (
            "In Messages.csv, row 9 reads “Only after Safety signs the release.” "
            "Open Jo’s 7:18 p.m. Toronto-time message to check the wording against "
            "the retained row."
        ),
        "setup": (
            "Included. Use one conversation per export, up to 100 MiB. Confirm the "
            "export timezone and map the participants. For iMessage HTML, you can "
            "supply referenced photos and stickers from the export folder."
        ),
        "limit": (
            "Direct messages appear in the confirmed pair’s transcript. Group "
            "imports link individual messages to their export and confirmed "
            "senders."
        ),
        "walkthrough": CONVERSATION_WALKTHROUGH,
        "kinds": (*OPERATIONS["imessage_import"].kinds, "text-message"),
        "requirement": INCLUDED,
    },
    "instagram_messages": {
        "label": "Import Instagram messages",
        "description": (
            "Choose conversations from an extracted Instagram export and review "
            "the messages, referenced photos and videos before publishing."
        ),
        "example": (
            "A message about a delivery includes a photo. Open the original "
            "JSON entry to check which file the sender shared."
        ),
        "setup": (
            "Included. Keep the original folders and map senders to case people. "
            f"Each review accepts up to {instagram_parser.MAX_PAGES} numbered JSON "
            f"pages and {instagram_parser.MAX_MESSAGES:,} messages."
        ),
        "limit": (
            "Check page gaps and missing attachments. Messages with unresolved "
            "senders remain in the source."
        ),
        "kinds": ("document", "image", "text-message"),
        "requirement": INCLUDED,
    },
    "telegram_channel": {
        "label": "Review public Telegram posts",
        "description": (
            "Compare posts from two supplied channel exports and check the original "
            "JSON before linking a post to a person."
        ),
        "example": (
            "A ferry notice changed from Pier 2 to Pier 4. Match the post ID "
            "across captures and check the reported edit time."
        ),
        "setup": (
            "Included. Use local storage with external services off. Supply one "
            "permitted public channel export from Telegram Desktop at a time, "
            f"up to {telegram.MAX_BYTES // 1024} KiB "
            f"and {telegram.MAX_ENTRIES} entries."
        ),
        "limit": (
            "The file covers only the exporting user’s messages. A missing post "
            "does not prove deletion."
        ),
        "kinds": ("document",),
        "requirement": INCLUDED,
    },
    "screenshot_messages": {
        "label": "Import messages from screenshots",
        "description": (
            "Review suggested message text and direction, check overlaps, then save "
            "approved messages linked to their source regions."
        ),
        "example": (
            "Both screenshots show Jo’s reply about a signed release. Check the "
            "sender, time and highlighted bubbles before saving one message "
            "linked to both screenshots."
        ),
        "setup": (
            "Requires a configured vision model. Use up to eight JPEG or PNG "
            "screenshots of one supported direct phone chat. Confirm both case "
            "people."
        ),
        "limit": (
            "Cropped text or times can be unclear. Hold uncertain messages for "
            "review and label any time estimates."
        ),
        "kinds": (*OPERATIONS["screenshot_messages"].kinds, "text-message"),
        "requirement": MODEL,
    },
    "call_history": {
        "label": "Import call history from CSV",
        "description": (
            "Review phone and FaceTime calls, check proposed person matches "
            "and decide how to handle possible repeats across exports."
        ),
        "example": (
            "Two exports from the same line show an outgoing call at 7:18 p.m. "
            "Compare their source rows before deciding whether to keep both."
        ),
        "setup": (
            "Included. Identify the line or account and confirm the export timezone. "
            "Use the supported seven-column UTF-8 format, up to "
            f"{call_history.MAX_ROWS:,} rows and {call_history.MAX_BYTES // MIB} MiB."
        ),
        "limit": (
            "Contact names and numbers come from the export. A zero duration "
            "alone cannot tell you whether someone answered."
        ),
        "kinds": ("document", *CALL_KINDS),
        "requirement": INCLUDED,
    },
    "vehicle_locations": {
        "label": "Import vehicle locations from CSV",
        "description": (
            "Preview an Asset Location export and publish mapped vehicle "
            "observations with their source rows."
        ),
        "example": (
            "The Bay 4 case has two van readings, Depot on row 18 and North gate "
            "on row 19. Confirm the van and Toronto timezone, then open the "
            "published observations to check the retained source rows."
        ),
        "setup": (
            "Included for the nine-column UTF-8 Asset Location format, up to 100 "
            "MiB and 100,000 rows. Confirm timezone, time interpretation and "
            "vehicle mapping."
        ),
        "limit": (
            "The export reports addresses. Positions plotted from address lookup "
            "remain estimates."
        ),
        "walkthrough": LOCATION_WALKTHROUGH,
        "kinds": ("vehicle-location",),
        "requirement": INCLUDED,
    },
}

EVIDENCE_FAMILIES = (
    {
        "id": "",
        "label": "All tools",
        "kinds": tuple(item["kind"] for item in EVIDENCE_TYPES),
    },
    {
        "id": "documents",
        "label": "Documents & text",
        "description": (
            "Read documents with source references, compare writing and inspect the "
            "exact words behind a claim."
        ),
        "kinds": ("document", "text"),
    },
    {
        "id": "images",
        "label": "Images",
        "description": (
            "Inspect recorded image details, read signs and check possible plate "
            "readings against the original."
        ),
        "kinds": ("image",),
    },
    {
        "id": "audio",
        "label": "Audio",
        "description": (
            "Inspect a recording’s properties or replay a passage alongside a "
            "suggested transcript."
        ),
        "kinds": ("audio",),
    },
    {
        "id": "communications",
        "label": "Messages & calls",
        "description": (
            "Read conversations in order, check a message against its source and "
            "compare recorded call activity."
        ),
        "kinds": COMMUNICATION_KINDS,
    },
    {
        "id": "locations",
        "label": "Locations",
        "description": (
            "Follow reported positions and addresses into possible trips, then "
            "inspect the observations they depend on."
        ),
        "kinds": LOCATION_KINDS,
    },
)


def _analysis_requirement(name):
    if name in GEOGRAPHIC_OPERATIONS:
        return GEOGRAPHIC
    if requires_inference(name, {"include_summary": False, "semantic_links": False}):
        return MODEL
    if requires_inference(name, {"include_summary": True, "semantic_links": True}):
        return OPTIONAL_AI
    return INCLUDED


def catalogue_context(family_id=""):
    """Filter the public inventory without inspecting cases or contacting a service."""
    family = next(
        (item for item in EVIDENCE_FAMILIES if item["id"] == family_id),
        EVIDENCE_FAMILIES[0],
    )
    profiles = [item for item in EVIDENCE_TYPES if item["kind"] in family["kinds"]]
    sections = []
    for category, inventory in (
        ("analysis", ANALYSES),
        ("reports", REPORTS),
        ("imports", IMPORTS),
    ):
        rows = []
        for identifier, row in inventory.items():
            if category == "analysis":
                row = row | {
                    "kinds": OPERATIONS[identifier].kinds,
                    "requirement": _analysis_requirement(identifier),
                }
            inputs = [
                {"kind": item["kind"], "label": item["label"]}
                for item in profiles
                if item["kind"] in row["kinds"]
            ]
            if inputs:
                rows.append({**row, "id": identifier, "evidence_types": inputs})
        if category == "analysis" and family["id"] == "communications":
            first = (
                "sessions",
                "comm_patterns",
                "conversation_link",
                "session_summaries",
            )
            rows.sort(
                key=lambda row: (
                    first.index(row["id"]) if row["id"] in first else len(first)
                )
            )
        if rows:
            sections.append({"id": category, "rows": rows})
    return {
        "evidence_families": EVIDENCE_FAMILIES,
        "selected_family": family,
        "unknown_family": family_id != family["id"],
        "evidence_groups": profiles,
        "capability_sections": sections,
        "tool_count": sum(len(section["rows"]) for section in sections),
    }
