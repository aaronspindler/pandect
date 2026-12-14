"""Versioned finding visibility for publication, upgrade and case transfer."""

import re

from django.db.models import Q

from core.analysis.review_signals import classify_review_signal_v1

REPORT_OPERATIONS = (
    "comm_patterns",
    "session_summaries",
    "style_profiles",
    "text_topics",
)
REPORT_DETAIL_LABELS = {
    "conversation_link": (
        "Unresolved reference suggestion",
        "continued_topic",
        "correction",
    ),
    "style_change": (
        "Group A coverage",
        "Group B coverage",
        "Mean message words",
        "Mean sentence words",
        "Possible observed-style change interval",
        "Punctuation per 100 words",
        "Recurring wording comparison",
        "Uppercase letter ratio",
        "Vocabulary ratio",
    ),
    "transcription": (
        "Coarse transcript candidate",
        "Interval without transcribed text",
        "Unresolved recording interval",
    ),
}
ADJACENCY_BASIS = "temporal adjacency; lexical overlap is a separate weak content cue"
RUN_DETAIL_OPERATIONS = (
    "audio_metadata",
    "geocode_locations",
    "image_metadata",
    "native_text",
    "ocr",
    "qr_codes",
    "sessions",
)
RUN_DETAIL_LABELS = {
    "claim_comparison": (
        "Source claim",
        "Same original as claim source",
        "Exact copy of claim source",
    ),
    "entities": ("Date candidate", "Amount candidate"),
    "geographic_context": (
        "Map context excluded",
        "Map context unavailable",
        "Map reference coverage",
    ),
    "location_quality": ("Source-row ordering discrepancy",),
    "image_similarity": ("Image comparison inconclusive",),
    "movement_routines": (
        "Period A observation coverage",
        "Period B observation coverage",
        "Selected calendar-month coverage",
    ),
    "normalize_addresses": ("Address derivative",),
    "plate_ocr": ("Plate search coverage",),
    "transcription": ("Digital-zero recording interval",),
    "travel_discrepancies": ("Source-row ordering discrepancy",),
}
ROUTINE_MAP_RELATIONS = ("Nearby feature", "Nearby map label; no boundary supplied")
# A feature name may contain line breaks. The retained relation follows the name.
ROUTINE_MAP_RELATION_LINE = (
    r"\nSpatial relation: ("
    + "|".join(map(re.escape, ROUTINE_MAP_RELATIONS))
    + r")(?=\n|$)(?!.*\nSpatial relation: )"
)
OBSERVATION_COVERAGE = (
    "No configured discrepancy found; source accuracy remains unknown.",
    "No usable coordinates; spatial checks unavailable",
)
BLANK_RUN_DETAILS = {
    "claim_comparison": "Unresolved",
    "plate_ocr": "",
}
SINGLETON_RUN_DETAILS = {
    "spatial_groups": (re.compile(r"^Spatial group [0-9]+$"), "Observations"),
    "candidate_visits": (
        re.compile(r"^Place [0-9]+ visit frequency$"),
        "Candidate visits",
    ),
    "movement_routines": (
        re.compile(r"^Place [0-9]+ → place [0-9]+$"),
        "Candidate journeys",
    ),
}


def is_run_detail(operation, item):
    """Recognize saved context that does not belong in Findings."""
    label = item.get("label", "")
    text = item.get("text", "").strip()
    if rule := SINGLETON_RUN_DETAILS.get(operation):
        pattern, measure = rule
        if pattern.fullmatch(label) and item.get("values", {}).get(measure) == 1:
            return True
    return (
        operation in RUN_DETAIL_OPERATIONS
        or label == "Unsupported retained input"
        or label in RUN_DETAIL_LABELS.get(operation, ())
        or operation == "geographic_context"
        and item.get("values", {}).get("Spatial relation") in ROUTINE_MAP_RELATIONS
        or operation == "location_quality"
        and label == "Observation quality"
        and text in OBSERVATION_COVERAGE
        or operation in BLANK_RUN_DETAILS
        and (not BLANK_RUN_DETAILS[operation] or label == BLANK_RUN_DETAILS[operation])
        and not text
        or operation == "plate_ocr"
        and item.get("values", {}).get("Weak plate region") is True
    )


def _legacy_run_details():
    """Match known legacy output without loading canonical result payloads."""
    details = (
        Q(result__run__operation__in=RUN_DETAIL_OPERATIONS)
        | Q(label="Unsupported retained input")
        | Q(
            result__run__operation="geographic_context",
            search_text__regex=ROUTINE_MAP_RELATION_LINE,
        )
        | Q(
            result__run__operation="location_quality",
            label="Observation quality",
            preview__in=OBSERVATION_COVERAGE,
        )
        | Q(result__run__operation="plate_ocr", weak=True)
        | Q(
            result__run__operation="claim_comparison",
            label="Unresolved",
            search_text__startswith="Unresolved\n\nText basis: ",
            search_text__contains=(
                "\nReason: No relevant passage was identified in this source."
            ),
        )
        | Q(
            result__run__operation="plate_ocr",
            label__startswith="Possible plate · region ",
            search_text__regex=(
                r"^[^\n]+\n\nRecognition status: No plate-length text recognized\n"
            ),
        )
    )
    for operation, labels in RUN_DETAIL_LABELS.items():
        details |= Q(result__run__operation=operation, label__in=labels)
    for operation, (pattern, measure) in SINGLETON_RUN_DETAILS.items():
        details |= Q(
            result__run__operation=operation,
            label__regex=pattern.pattern,
            search_text__regex=rf"\n{measure}: 1(\n|$)",
        )
    return details


def is_result_detail(operation, item):
    """Keep routine report rows in the saved run."""
    label = item.get("label")
    return (
        operation in REPORT_OPERATIONS
        or item.get("report_only") is True
        or label in REPORT_DETAIL_LABELS.get(operation, ())
        or (
            operation == "conversation_link"
            and label == "Candidate exchange sequence"
            and item.get("values", {}).get("basis") == ADJACENCY_BASIS
            and classify_review_signal_v1(operation, item) != "native_reply"
        )
        or (
            operation == "transcription"
            and label == "Transcript segment candidate"
            and (
                not item.get("text", "").strip()
                or classify_review_signal_v1(operation, item) != "uncertain_speech"
            )
        )
    )


def _legacy_report_details():
    # Match known legacy projections without loading canonical result JSON.
    details = (
        Q(result__run__operation__in=REPORT_OPERATIONS)
        | (
            Q(
                result__run__operation="conversation_link",
                label="Candidate exchange sequence",
                weak=False,
                search_text__contains=f"\nbasis: {ADJACENCY_BASIS}",
            )
            & ~Q(review_signal="native_reply")
        )
        | (
            Q(
                result__run__operation="transcription",
                label="Transcript segment candidate",
            )
            & ~Q(review_signal="uncertain_speech")
        )
    )
    for operation, labels in REPORT_DETAIL_LABELS.items():
        details |= Q(result__run__operation=operation, label__in=labels)
    return details


def materialize_catalogue_visibility(findings):
    """Store visibility consistently for new, existing, and transferred projections."""
    unclassified = findings.filter(catalogue_visibility="finding")
    unclassified.filter(_legacy_report_details()).update(
        catalogue_visibility="report_detail"
    )
    unclassified.filter(_legacy_run_details()).update(catalogue_visibility="run_detail")
