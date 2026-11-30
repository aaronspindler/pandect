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
    "Check the two notices",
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
            "MiB of extracted text. Scanned PDF pages need separately approved "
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
            "Analysis accepts 16-bit PCM WAV or AAC in M4A, mono or stereo at 8–48 "
            "kHz, up to 30 minutes. Original bytes and decoded audio each have a 16 "
            "MiB limit. Transcription supports English."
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
            "Add a message, import a supported iMessage or WhatsApp CSV, or review "
            "supported direct-chat screenshots."
        ),
        "formats": (
            "CSV imports accept the documented message-export profiles. Imported "
            "attachment references stay with the source. Screenshot imports require "
            "an approved vision model."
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
            "Add a FaceTime record, then attach supplied audio or a transcript "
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
            "Page 2 of Invitation.pdf reads “Dinner starts at 6 p.m. in the garden "
            "room.” Open the cited page to see the printed time and place."
        ),
        "setup": (
            "Included. Use UTF-8 text, an individual EML email, or an unencrypted PDF."
        ),
        "limit": (
            "OCR for scanned pages needs separate case approval. On a PDF with "
            "columns, the extracted reading order can differ from the page."
        ),
        "walkthrough": PUBLIC_SOURCES_WALKTHROUGH,
    },
    "image_metadata": {
        "label": "Inspect an image’s recorded details",
        "description": (
            "Compare an image’s decoded dimensions with the time, location, camera "
            "and software details embedded in the file."
        ),
        "example": (
            "A photo of an invitation is 2,400 × 1,600 pixels. Its camera timestamp "
            "reads 18:17 and has no timezone."
        ),
        "setup": "Included for supported JPEG and single-frame PNG files.",
        "limit": (
            "Camera tags can be edited or absent. A time without an offset can be "
            "hard to line up with records from another timezone."
        ),
        "walkthrough": CHRONOLOGY_WALKTHROUGH,
    },
    "audio_metadata": {
        "label": "Inspect a recording",
        "description": (
            "Read the recording’s duration, format, sample rate and channels, and "
            "inspect intervals with unusual sample values."
        ),
        "example": (
            "The call record reports two minutes. Its attached Message.wav contains "
            "18 seconds of mono audio."
        ),
        "setup": "Included for supported WAV or M4A files and retained call audio.",
        "limit": (
            "The recording covers only those 18 seconds. Its sample levels cannot "
            "explain why the durations differ."
        ),
    },
    "ocr": {
        "label": "Read printed text in images and scans",
        "description": (
            "Review candidate printed-English text beside its source image or "
            "scanned PDF page."
        ),
        "example": (
            "For a photo of an invitation, the AI suggests “Garden Room”. Open the "
            "original image to check whether the second word reads “Room” or "
            "“Rooms”."
        ),
        "setup": (
            "Requires a vision model approved by the case owner. Supports JPEG, PNG "
            "and scanned PDF pages."
        ),
        "limit": (
            "Characters can be misread. The result cites the source image or page, "
            "and records omitted pages."
        ),
    },
    "plate_ocr": {
        "label": "Read a possible vehicle plate",
        "description": (
            "Inspect possible plate regions, their cropped images and suggested "
            "characters."
        ),
        "example": (
            "On Yard.jpg, a highlighted crop has the AI reading “HBR 204.” Open the "
            "crop to compare the middle character with the original."
        ),
        "setup": (
            "Requires a case-approved vision model and one supported JPEG or PNG."
        ),
        "limit": (
            "Angle, blur and plate layout affect detection. A reading alone cannot "
            "identify an owner or driver."
        ),
    },
    "transcription": {
        "label": "Transcribe a recording",
        "description": (
            "Review suggested English speech at the relevant point in a recording "
            "and see which intervals were covered."
        ),
        "example": (
            "In a fictional voicemail, the AI suggests “I’ll bring dessert” at "
            "00:06–00:09. Replay those seconds to check the words."
        ),
        "setup": (
            "Requires a case-approved transcription model and supported English WAV "
            "or M4A audio."
        ),
        "limit": (
            "The recording can contain gaps or indistinct speech. Speaker identity "
            "remains unknown."
        ),
    },
    "narrative_relationships": {
        "label": "Review relationships described in text",
        "description": (
            "Find possible links that a source reports, denies or qualifies, with "
            "the original quotation attached."
        ),
        "example": (
            "A note reads “Lee gave Pat the spare key.” The AI suggests a reported "
            "transfer and cites that sentence. The note leaves who currently holds "
            "the key open."
        ),
        "setup": (
            "Requires a case-approved text model and original text or a saved "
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
            "A reservation email contains “bookings@example.org” and “$45”. Open "
            "each match in the saved email text to see what the amount was for."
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
            "The phrase “see you soon” occurs three times in a selection of "
            "original messages. Open the examples to read how the phrase was used."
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
    "style_change": {
        "label": "Compare writing across periods",
        "description": (
            "Compare two groups of original writing and inspect the passages behind "
            "differences in word use or punctuation."
        ),
        "example": (
            "October messages contain more question marks than November messages in "
            "the selected samples. Check their sizes and the passages behind the "
            "difference."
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
            "An invitation and a reminder both say “Dinner starts at 6 p.m. in the "
            "garden room.” The matching passages lead back to each original."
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
    "text_topics": {
        "label": "Count keywords and review topics",
        "description": (
            "See which words recur. An optional AI summary suggests topics with "
            "quotations from the selected material."
        ),
        "example": (
            "“Dinner” appears in a set of messages about several meals. An optional "
            "AI suggestion groups the discussion under “dinner plans” and quotes "
            "the messages it used."
        ),
        "setup": (
            "Keyword counts are included. Topic suggestions and summaries require a "
            "case-approved text model."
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
            "In a separate message about a rehearsal, Lee writes “Please cancel my "
            "seat for Sunday.” The AI suggests a cancellation and quotes Lee’s "
            "words."
        ),
        "setup": (
            "Requires a case-approved text model and usable original text, "
            "extraction or transcript."
        ),
        "limit": (
            "The message records a request. Whether anyone cancelled the seat "
            "remains open."
        ),
    },
    "claim_comparison": {
        "label": "Compare a quoted claim with other sources",
        "description": (
            "Select a statement and review passages that may support it, conflict "
            "with it or leave it unresolved."
        ),
        "example": (
            "A message says “The booking is for six.” A confirmation email says “7 "
            "p.m.” The AI flags a possible conflict. Check both dates and booking "
            "details before drawing a conclusion."
        ),
        "setup": (
            "Requires a case-approved text model. Select a quote in a message or "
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
            "The dinner messages at 7:12 and 7:18 p.m. Toronto time appear in the "
            "same inferred session under a 60-minute gap setting."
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
            "On Thursday, 5 November 2026, Sam wrote at 7:12 p.m. and Jo at 7:18 "
            "p.m. Toronto time. The two selected records are six minutes apart."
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
            "In a separate exchange, a message about returning a key is followed by "
            "a call record four minutes later. Open both records to check the "
            "times."
        ),
        "setup": (
            "Timing and shared-word comparisons run locally. Suggestions about a "
            "specific connection need retained text and a case-approved model."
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
            "The AI suggests “Sam asked about Friday dinner. Jo said they would "
            "check their shift.” Its two citations lead to Messages.csv, rows 5 and "
            "9. Whether Friday was confirmed remains open."
        ),
        "setup": (
            "Requires a case-approved text model and selected direct messages "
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
            "Rows 6 and 12 say “14 Dock St” and “14 Dock Street”. Both produce the "
            "same address comparison key."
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
            "One row reports a receipt at 08:10 UTC for an observation at 08:12 "
            "UTC. The check flags that the receipt precedes the observation."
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
            "With a 100 m radius, two points 40 m apart appear in one group. Both "
            "original positions remain visible."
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
            "A yard photo already has a retained plate match. Add that link to a "
            "sighting group and select a retained witness statement disputing the "
            "reading as contrary evidence."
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
            "Enter the depot’s coordinates and a 100 m radius. A recorded point 40 "
            "m from the centre appears inside it."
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
            "Three nearby van positions from 08:00 to 08:10 UTC form a possible "
            "stop under a five-minute minimum span."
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
            "Three van positions progress from the depot past a junction toward "
            "Dock Street. The result lists the samples and the largest gap between "
            "them."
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
            "Depot-to-yard journeys appear three times in the first period and once "
            "in the second. The comparison also shows how many observations each "
            "period contains."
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
            "A van observation and a separate person observation fall 40 m and two "
            "minutes apart under a 100 m, ten-minute search."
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
            "Two rows place the same van 3 km apart at 09:00 UTC. The equal-time "
            "jump points back to both rows."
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
            "Two records for the same delivery give different entrances. Compare "
            "the reported time, place and source of each account."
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
            "“The van is due at Dock Street at 08:24” is compared with the 08:24 "
            "UTC Dock Street vehicle record. Both sources appear in the comparison."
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
            "For “14 Dock Street”, the configured service returns two possible "
            "matches. Review their labels before choosing one for the map."
        ),
        "setup": (
            "Requires a configured Nominatim-compatible service. An external "
            "destination needs case-owner approval."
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
            "A lookup near the depot returns a mapped warehouse. Open its map "
            "reference beside the vehicle observation."
        ),
        "setup": (
            "Requires usable coordinates and a configured Overpass-compatible "
            "service. An external destination needs case-owner approval."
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
            "Of two retained call records, one reports two minutes. The other "
            "supplies no duration. The report keeps both and totals the known "
            "duration."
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
            "Vehicle locations.csv records the depot at 08:12 UTC on row 18 and "
            "Dock Street at 08:24 UTC on row 19. The possible trip spans 12 "
            "minutes."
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
            "The retained series jumps from 08:24 to 10:24 UTC. The report exposes "
            "a two-hour gap for review."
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
            "One CSV row reports 24 km/h eastbound. The next has a dash in Speed. "
            "Only the first contributes a known speed."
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
            "Invitation.pdf and Invitation copy.pdf have the same SHA-256 checksum. "
            "Open both records to check who supplied each file."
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
        "label": "Import a message CSV",
        "description": (
            "Review a supported iMessage or WhatsApp export and retain each "
            "published message with its original CSV row."
        ),
        "example": (
            "In Messages.csv, row 9 reads “Let me check my shift.” Jo’s message at "
            "7:18 p.m. Toronto time links back to that row."
        ),
        "setup": (
            "Included. Use one conversation per supported UTF-8 CSV, up to 100 MiB. "
            "Confirm the export timezone and map the participants."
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
    "screenshot_messages": {
        "label": "Import messages from screenshots",
        "description": (
            "Review suggested message text and direction, check overlaps, then save "
            "approved messages linked to their source regions."
        ),
        "example": (
            "From a separate chat screenshot, the AI suggests “I’ll bring dessert.” "
            "Check the message bubble, confirm the sender and time, then inspect "
            "the image region attached to the saved message."
        ),
        "setup": (
            "Requires a case-approved vision model. Use up to eight JPEG or PNG "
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
    "vehicle_locations": {
        "label": "Import vehicle locations from CSV",
        "description": (
            "Preview an Asset Location export and publish mapped vehicle "
            "observations with their source rows."
        ),
        "example": (
            "Row 18 records the depot and row 19 records Dock Street. After the "
            "timezone and van are confirmed, both addresses retain their original "
            "row references."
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
