"""Format identities shared by message CSV import and conversation display."""

IMESSAGE_PARSER_VERSION = "imessage-csv-v1"
WHATSAPP_PARSER_VERSION = "whatsapp-csv-v1"
IMPORT_FORMAT_LABELS = {
    IMESSAGE_PARSER_VERSION: "iMessage",
    WHATSAPP_PARSER_VERSION: "WhatsApp",
}


def source_row_description(document_id, row, parser_version):
    return f"Retained message CSV export {document_id}, row {row}; {parser_version}"
