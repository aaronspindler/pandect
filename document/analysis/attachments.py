"""Compare a verified retained file with selected email attachments locally."""

from contextlib import nullcontext
from datetime import timedelta
from time import monotonic

from django.conf import settings
from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.evidence.types import FILE_KINDS
from core.parser_contract import MAX_BYTES
from core.parsers import preview_slot, read_source, run_parser
from core.storage import verify_file_contents
from core.usage_budget import reserve_request
from document.attachment_parser import MAX_ATTACHMENT, VERSION
from document.email_parser import is_email_filename

MAX_EMAILS = 8
SELECTION_ERROR = f"Choose one file to find and 1–{MAX_EMAILS} .eml documents."


def is_email(kind, item):
    return kind == "document" and is_email_filename(item.original_filename)


def selected_files(sources):
    targets, emails = [], []
    for source in sources:
        if (
            source.kind not in FILE_KINDS
            or source.derived_result_id
            or source.attachment
        ):
            raise ValidationError("Choose original files, without saved extractions.")
        if is_email(source.kind, source.item):
            emails.append(source)
        else:
            targets.append(source)
    if len(targets) != 1 or not 1 <= len(emails) <= MAX_EMAILS:
        raise ValidationError(SELECTION_ERROR)
    target = targets[0]
    if not 0 < target.item.byte_size <= MAX_ATTACHMENT:
        raise ValidationError("Choose a nonempty file up to 4 MiB to find.")
    if sum(s.item.byte_size for s in sources) > min(
        MAX_BYTES, settings.PANDECT_ANALYSIS_MAX_BYTES
    ):
        raise ValidationError(
            "Together the originals exceed the comparison size limit.",
            code="source_material_limit",
        )
    return target, emails


def verify_originals(sources, *, actor_id=None):
    """One deadline per selection. Interactive checks also share a preview slot."""
    case_id = sources[0].item.case_id
    if actor_id is not None and not reserve_request(
        "attachment-checks",
        actor_id,
        case_id,
        installation_limit=144,
        account_limit=36,
        case_limit=72,
        window=timedelta(minutes=1),
    ):
        raise AnalysisError("original_review_rate_limit")
    with preview_slot(actor_id, case_id) if actor_id is not None else nullcontext():
        deadline = monotonic() + (5 if actor_id is not None else 45)
        for source in sources:
            verify_file_contents(source.item, case_id, deadline=deadline)


def compare(sources, parameters, *, report_progress, read=None):
    target, emails = selected_files(sources)
    if read is None:
        verify_originals([target])
        read = read_source
    else:
        # Import has a bounded reader for staged files, not live storage.
        read(target)
    expected = target.item.sha256
    items = []
    matches = differences = skipped = unavailable = 0
    for index, email in enumerate(emails, 1):
        content, checksum = read(email)
        try:
            parsed = run_parser("email_attachments", content)
        except AnalysisError as error:
            if error.code != "malformed_input":
                raise
            parsed = {"parts": [], "version": VERSION, "reason": "Malformed email."}
        common = {
            "Email SHA-256": checksum,
            "File SHA-256": expected,
            "Parser": parsed["version"],
        }
        for part in parsed["parts"] or [parsed]:
            path = part.get("path")
            values = common.copy()
            anchor = email.anchor()
            if path:
                anchor["email_part"] = path
                values.update(
                    {
                        "MIME part": path,
                        "Reported name": part.get("filename", "Missing or unclear"),
                        "Reported type": part.get("type", "Missing or unclear"),
                        "Transfer encoding": part.get("encoding", "Missing or unclear"),
                    }
                )
                if "warning" in part:
                    values["Name warning"] = part["warning"]
            if "reason" in part:
                values["Reason"] = part["reason"]
                if path:
                    skipped += 1
                    label = "Part withheld"
                else:
                    unavailable += 1
                    label = "Email withheld"
            elif not path:
                label = "No attachment listed"
            else:
                values["Decoded bytes"] = part["size"]
                values["Attachment SHA-256"] = part["sha256"]
                if part["sha256"] == expected and part["size"] == target.item.byte_size:
                    matches += 1
                    label = "Matching attachment"
                else:
                    differences += 1
                    label = "Different attachment"
            items.append(
                {
                    "label": label,
                    "source_ids": [email.id, target.id],
                    "anchors": [anchor, target.anchor()],
                    "values": values,
                    "report_only": True,
                }
            )
        report_progress(index * 95 // len(emails))
    warnings = [
        "Matching size and SHA-256 cannot establish authorship, authenticity, "
        "copying direction or independent corroboration."
    ]
    if skipped or unavailable:
        warnings.append(
            "Withheld parts and unreadable emails could contain more copies. "
            "Inspect the cited originals."
        )
    return output(
        f"Matching attachments ({matches}) across {len(emails)} selected "
        f"{'email' if len(emails) == 1 else 'emails'}.",
        items=items,
        metrics={
            "Selected emails": len(emails),
            "Matching attachments": matches,
            "Different attachments": differences,
            "Parts withheld": skipped,
            "Emails withheld": unavailable,
        },
        warnings=warnings,
        outcome="partial" if skipped or unavailable else "complete",
    )
