"""Transactional intake and confirmed background publication requests."""

from datetime import timedelta
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404

from cases.permissions import get_case
from core.analysis.errors import AnalysisError
from core.analysis.operations import OPERATIONS
from core.analysis.services import start_run
from core.analysis.source_resolution import resolve_inputs
from core.evidence.queries import get_evidence
from core.models import AnalysisRun
from core.storage import (
    file_integrity,
    retain_uploaded_originals,
    staged_file_upload,
    verify_file_contents,
)
from core.usage_budget import reserve
from document.models import DocumentEvidence
from phone.analysis.deterministic.imessage import (
    DATE_BOUND_FIELDS,
    MAX_READY_ROWS,
    MAX_SOURCE_ROWS,
    message_import_roles,
)
from phone.message_csv import import_file_limit
from phone.message_import_files import (
    attachment_manifest_sha256,
    require_fresh_image_review,
)


def start_preview(actor, case_id, values, *, source_format="csv", html_batch=None):
    original = values.get("file")
    if original:
        get_case(actor, case_id, edit=True)
        if original.size > import_file_limit():
            raise AnalysisError("imessage_import_limit")
    with (
        staged_file_upload(original, limit=import_file_limit()),
        retain_uploaded_originals() as originals,
    ):
        case = get_case(actor, case_id, edit=True, lock=True)
        if original:
            metadata = file_integrity(DocumentEvidence(file=original).file)
            if metadata["byte_size"] > import_file_limit():
                raise AnalysisError("imessage_import_limit")
            title = (
                values.get("title")
                or f"Messages: {metadata['original_filename']}"[:255]
            )
            document = DocumentEvidence.objects.filter(
                case=case, uploaded_by=actor, submission_id=values["submission_id"]
            ).first()
            if document:
                if (
                    document.sha256 != metadata["sha256"]
                    or document.title != title
                    or document.source != values.get("source", "")
                ):
                    raise ValidationError(
                        "This upload submission was already used for "
                        "different material. Start another import."
                    )
            elif source_format == "html":
                document = DocumentEvidence.objects.filter(
                    case=case,
                    uploaded_by=actor,
                    is_archived=False,
                    title=title,
                    source=values.get("source", ""),
                    original_filename=metadata["original_filename"],
                    byte_size=metadata["byte_size"],
                    sha256=metadata["sha256"],
                ).first()
                if document:
                    verify_file_contents(document, case.pk)
            if not document:
                document = DocumentEvidence(
                    case=case,
                    uploaded_by=actor,
                    title=title,
                    source=values.get("source", ""),
                    file=original,
                    submission_id=values["submission_id"],
                )
                document.full_clean()
                document.save()
                originals.append(document.file)
        else:
            document = get_evidence(case, "document", values["document"].pk, lock=True)
            if document.byte_size > import_file_limit():
                raise AnalysisError("imessage_import_limit")
        submission_id = uuid5(
            values["submission_id"],
            "html-preview" if source_format == "html" else "imessage-preview",
        )
        html_parameters = {}
        if source_format == "html":
            html_parameters = {"source_format": "html", "html_media": True}
            if html_batch is not None:
                html_parameters["html_batch"] = html_batch
            else:
                # A native submission may be retried across an application upgrade.
                existing = (
                    AnalysisRun.objects.filter(
                        case=case,
                        requested_by=actor,
                        submission_id=submission_id,
                        operation="imessage_import",
                    )
                    .values_list("parameters", flat=True)
                    .first()
                )
                if existing is not None and "html_media" not in existing:
                    html_parameters.pop("html_media")
        return start_run(
            actor,
            case.pk,
            "imessage_import",
            [{"kind": "document", "id": str(document.pk)}],
            parameters={
                "phase": "preview",
                **html_parameters,
                "timezone": values["timezone"],
                **{
                    field: values[field].isoformat()
                    for field in DATE_BOUND_FIELDS
                    if values.get(field) is not None
                },
            },
            submission_id=submission_id,
        )


def preview_source(preview, case):
    if (
        preview.operation != "imessage_import"
        or preview.parameters.get("phase") != "preview"
    ):
        raise Http404("Message import not found.")
    sources = resolve_inputs(preview, case)
    if len(sources) != 1 or sources[0].kind != "document":
        raise AnalysisError("source_unavailable")
    return sources[0]


@transaction.atomic
def confirm_import(actor, case_id, preview_id, people, *, reviewed_manifest=None):
    case = get_case(actor, case_id, edit=True, lock=True)
    try:
        preview = (
            AnalysisRun.objects.select_for_update()
            .select_related("result")
            .get(
                pk=preview_id,
                case=case,
                operation="imessage_import",
                method_version=OPERATIONS["imessage_import"].version,
                parameters__phase="preview",
                status__in=("complete", "partial"),
                result__case=case,
            )
        )
    except AnalysisRun.DoesNotExist:
        raise ValidationError(
            "Wait for the message review to finish before importing."
        ) from None
    document = preview_source(preview, case).item
    metrics = preview.result.data.get("metrics", {})
    ready_rows = metrics.get("ready_rows", 0)
    if not ready_rows:
        raise ValidationError("This review has no ready messages to import.")
    summary = preview.result.data.get("imessage", {})
    if not isinstance(people, dict) or set(people) != set(
        message_import_roles(summary)
    ):
        raise ValidationError(
            "Choose a person for each participant shown in the review."
        )
    parameters = {
        "phase": "import",
        "timezone": preview.parameters["timezone"],
        **{
            field: preview.parameters[field]
            for field in DATE_BOUND_FIELDS
            if field in preview.parameters
        },
        "preview_run_id": str(preview.pk),
        "people": people,
    }
    submission_id = uuid5(preview.pk, "confirmed-import")
    # An old confirmation can be replayed after the form stops choosing a route.
    previous = AnalysisRun.objects.filter(
        case=case,
        operation="imessage_import",
        parameters__phase="import",
        parameters__preview_run_id=str(preview.pk),
        submission_id=submission_id,
    ).first()
    if previous is not None:
        if previous.requested_by_id != actor.pk:
            raise ValidationError("This review already has a confirmed import.")
        if "analysis" in previous.parameters:
            parameters["analysis"] = previous.parameters["analysis"]
    elif ready_rows > MAX_READY_ROWS or metrics.get("source_rows", 0) > MAX_SOURCE_ROWS:
        raise ValidationError(
            "Review a shorter export or a shorter date range before importing."
        )
    if preview.parameters.get("source_format") == "html":
        if previous is None and summary.get("image_paths"):
            require_fresh_image_review(preview)
        current_manifest = (
            previous.parameters.get("attachment_manifest_sha256")
            if previous
            else attachment_manifest_sha256(preview)
        )
        if reviewed_manifest != current_manifest:
            raise ValidationError(
                "The supplied attachments changed. "
                "Review the attachment count and confirm again."
            )
        parameters.update(
            source_format="html", attachment_manifest_sha256=current_manifest
        )
        if preview.parameters.get("html_media"):
            parameters["html_media"] = True
    if previous is None:
        for scope, subject, limit in (
            ("message_import_actor", actor.pk, 100_000),
            ("message_import_case", case.pk, 150_000),
            ("message_import_installation", "all", 500_000),
        ):
            if not reserve(
                scope, subject, amount=ready_rows, limit=limit, window=timedelta(days=1)
            ):
                raise ValidationError(
                    "The daily message import budget is full. "
                    "Try again after midnight UTC."
                )
    return start_run(
        actor,
        case.pk,
        "imessage_import",
        [{"kind": "document", "id": str(document.pk)}],
        parameters=parameters,
        submission_id=submission_id,
        previous_run=preview,
    )
