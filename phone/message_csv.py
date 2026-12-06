"""Source metadata shared by message import and conversation display."""

from datetime import UTC
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.utils.dateparse import parse_datetime

from core.csv_import import utc_candidates

IMESSAGE_PARSER_VERSION = "imessage-csv-v1"
HTML_PARSER_VERSION = "imessage-html-v1"
WHATSAPP_PARSER_VERSION = "whatsapp-csv-v1"
IMESSAGE_FORMATS = (IMESSAGE_PARSER_VERSION, HTML_PARSER_VERSION)
MAX_FILE_BYTES = 100 * 1024 * 1024
IMPORT_FORMAT_LABELS = {
    IMESSAGE_PARSER_VERSION: "iMessage",
    HTML_PARSER_VERSION: "iMessage HTML",
    WHATSAPP_PARSER_VERSION: "WhatsApp",
}


def import_file_limit():
    return min(settings.PANDECT_MAX_FILE_BYTES, MAX_FILE_BYTES)


def canonical_message_uuid(value):
    if len(value) == 36:
        try:
            canonical = str(UUID(value))
        except ValueError:
            return None
        if canonical == value.lower():
            return canonical
    return None


def message_uuid_key(native_id, parser_version):
    if parser_version in IMESSAGE_FORMATS:
        return canonical_message_uuid(native_id)
    return None


def interpret_message_time(raw, zone):
    if not raw:
        return None
    try:
        value = parse_datetime(raw)
    except ValueError as error:
        raise ValueError("Message Date is missing or invalid.") from error
    if value is None:
        raise ValueError("Message Date is missing or invalid.")
    if value.tzinfo is not None:
        return value.astimezone(UTC)
    candidates = utc_candidates(value, zone)
    if len(candidates) != 1:
        raise ValueError(
            "Message Date is ambiguous or does not exist in this timezone."
        )
    return candidates.pop()


def imported_message_time(context):
    raw = context.source_context.get("raw_fields", {}).get(
        "Message Date", context.raw_timestamp
    )
    try:
        return interpret_message_time(raw, ZoneInfo(context.timezone))
    except TypeError, ValueError, ZoneInfoNotFoundError, OverflowError:
        return None


def source_row_description(document_id, row, parser_version):
    if parser_version == HTML_PARSER_VERSION:
        return (
            f"Retained conversation HTML {document_id}, message {row}; {parser_version}"
        )
    return f"Retained message CSV export {document_id}, row {row}; {parser_version}"
