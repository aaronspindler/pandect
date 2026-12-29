"""Transient original-file inspection; no result or derivative is retained."""

from django.http import Http404

from cases.permissions import get_case_for_verified_user
from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.evidence.queries import scoped_evidence
from core.parsers import PREVIEW_BUSY_MESSAGE, preview_slot, read_source, run_parser
from document.email_parser import is_email_filename

MESSAGES = {
    "preview_busy": PREVIEW_BUSY_MESSAGE,
    "encrypted_pdf": "This PDF is encrypted. Download the original to inspect it.",
    "document_page_limit": "PDF previews support documents with 1–100 pages.",
    "invalid_document_page": "That page is not in this document.",
    "input_limit": "Document previews support files up to 16 MiB.",
    "extracted_text_limit": "The decoded text exceeds the 2 MiB reading limit.",
    "unsupported_document_format": "Preview supports PDF, UTF-8 text, and .eml files.",
    "email_headers_missing": "This .eml file has no readable message headers.",
    "email_header_limit": "The email exceeds the header size limit.",
    "email_structure_limit": "The email contains too many or deeply nested parts.",
    "source_changed": "The retained bytes no longer match this original's checksum.",
    "source_unavailable": "The original file is unavailable.",
}


def _check_access(item, actor_id):
    case = get_case_for_verified_user(actor_id, item.case_id)
    if (
        not scoped_evidence(case, "document")
        .filter(
            pk=item.pk,
            file=item.file.name,
            byte_size=item.byte_size,
            sha256=item.sha256,
        )
        .exists()
    ):
        raise Http404


def inspect_document(item, *, actor_id, page=1, render=False, bank_text=False):
    try:
        with preview_slot(actor_id, item.case_id):
            _check_access(item, actor_id)
            content, _ = read_source(Source(str(item.pk), "document", item))
            parsed = run_parser(
                "document_preview",
                content,
                options={
                    "page": page,
                    "render": render,
                    "email": is_email_filename(item.original_filename),
                    "bank_csv": item.original_filename.casefold().endswith(".csv"),
                    "bank_text": bank_text,
                },
            )
    finally:
        # Even a failed preview can return the surrounding evidence reader.
        _check_access(item, actor_id)
    if parsed.get("status") != "complete":
        raise AnalysisError(parsed.get("reason", "unsupported_document_format"))
    return parsed


def preview_message(error):
    return MESSAGES.get(
        error.code, "Preview unavailable. Download the original to inspect it."
    )
