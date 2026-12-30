"""Transient original-file inspection; no result or derivative is retained."""

from django.http import Http404

from cases.permissions import get_case_for_verified_user
from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.evidence.queries import scoped_evidence
from core.parsers import PREVIEW_BUSY_MESSAGE, preview_slot, read_source, run_parser
from document.email_parser import is_email_filename
from document.web_archive import archive_format

MESSAGES = {
    "preview_busy": PREVIEW_BUSY_MESSAGE,
    "encrypted_pdf": "This PDF is encrypted. Download the original to inspect it.",
    "document_page_limit": "PDF previews support documents with 1–100 pages.",
    "invalid_document_page": "That page is not in this document.",
    "input_limit": "Document previews support files up to 16 MiB.",
    "extracted_text_limit": "The decoded text exceeds the 2 MiB reading limit.",
    "unsupported_document_format": "Preview supports PDF, UTF-8, .eml and WARC.",
    "unsupported_wacz": "WACZ packages are unsupported. Choose a WARC file instead.",
    "invalid_warc": "Cannot read this WARC. Check for an incomplete export.",
    "warc_limit": "WARC previews support up to 100 records and 16 MiB after expansion.",
    "unsupported_warc_response": "This record has no supported HTTP response.",
    "email_headers_missing": "This .eml file has no readable message headers.",
    "email_header_limit": "The email exceeds the header size limit.",
    "email_structure_limit": "The email contains too many or deeply nested parts.",
    "source_changed": "The retained bytes no longer match this original's checksum.",
    "source_unavailable": "The original file is unavailable.",
}


def inspect_document(item, *, actor_id, page=1, render=False, warc_record=None):
    try:
        with preview_slot(actor_id, item.case_id):
            content, _ = read_source(Source(str(item.pk), "document", item))
            parsed = run_parser(
                "document_preview",
                content,
                options={
                    "page": page,
                    "render": render,
                    "email": is_email_filename(item.original_filename),
                    "archive": archive_format(item.original_filename),
                    "warc_record": warc_record,
                },
            )
    finally:
        # Reads may fail before we know the format. Recheck before showing
        # either the preview or an error inside the case workspace.
        case = get_case_for_verified_user(actor_id, item.case_id)
        if (
            not scoped_evidence(case, "document")
            .filter(
                pk=item.pk,
                byte_size=item.byte_size,
                sha256=item.sha256,
                file=item.file.name,
                is_archived=item.is_archived,
            )
            .exists()
        ):
            raise Http404
    if parsed.get("status") != "complete":
        raise AnalysisError(parsed.get("reason", "unsupported_document_format"))
    return parsed


def preview_message(error):
    return MESSAGES.get(
        error.code, "Preview unavailable. Download the original to inspect it."
    )
