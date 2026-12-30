"""Retain investigator submissions and manage the active evidence boundary."""

import logging
from dataclasses import dataclass
from functools import partial
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

from cases.permissions import get_case, get_case_for_verified_user
from core.analysis.automatic import start_added_evidence_analysis
from core.analysis.errors import AnalysisError
from core.evidence.capacity import EvidenceCapacityError
from core.evidence.form_registry import evidence_form
from core.evidence.forms import COMMON_FIELDS, EvidenceForm
from core.evidence.queries import duplicate_matches, get_evidence
from core.evidence.types import CALL_KINDS, FILE_KINDS, KINDS
from core.models.evidence import Evidence
from core.storage import retain_uploaded_originals, staged_file_upload
from phone.call_attachments import call_content_matches, save_call_content

DUPLICATE_SALT = "core.evidence.duplicate"
logger = logging.getLogger("pandect.evidence")


def _log_evidence_change(event, item):
    transaction.on_commit(
        partial(
            logger.info,
            "event=%s case_id=%s target=%s/%s",
            event,
            item.case_id,
            item._meta.object_name,
            item.pk,
        )
    )


class SubmissionConflict(Exception):
    pass


class SubmissionUnavailable(Exception):
    def __init__(self, form, *, storage=False):
        super().__init__()
        self.form = form
        self.storage = storage


@dataclass(frozen=True)
class DuplicateReview:
    matches: list[dict]
    confirmation: str


@dataclass(frozen=True)
class EvidenceSubmission:
    form: EvidenceForm
    item: Evidence | None = None
    created: bool = False
    duplicates: DuplicateReview | None = None
    conflict: str = ""


def duplicate_review(actor, case, kind, checksum, confirmation=""):
    if kind not in (*FILE_KINDS, "text"):
        return None
    identity = [str(case.pk), str(actor.pk), kind, checksum]
    try:
        if signing.loads(confirmation, salt=DUPLICATE_SALT) == identity:
            return None
    except signing.BadSignature:
        pass
    matches = list(duplicate_matches(case, checksum)[:11])
    if matches:
        return DuplicateReview(matches, signing.dumps(identity, salt=DUPLICATE_SALT))
    return None


def _matches_original(previous, form, kind, submission_id):
    if previous.sha256 != form.instance.sha256:
        return False
    if kind in FILE_KINDS:
        return (
            previous.original_filename == form.instance.original_filename
            and previous.declared_content_type == form.instance.declared_content_type
        )
    if kind in CALL_KINDS:
        earlier_content = previous.attachments.filter(
            case_id=previous.case_id,
            uploaded_by_id=previous.uploaded_by_id,
            submission_id=submission_id,
        ).first()
        return call_content_matches(earlier_content, form.cleaned_data)
    return True


def submit_evidence(actor, case_id, kind, data, files, *, public_source=None):
    """Validate and retain one product submission under the current case edit lock."""
    try:
        submission_id = UUID(data.get("submission_id", ""))
    except ValueError, AttributeError:
        submission_id = None
    model = KINDS[kind]
    form = None
    try:
        with (
            staged_file_upload(
                files.get("file"), limit=settings.PANDECT_MAX_FILE_BYTES
            ),
            retain_uploaded_originals() as originals,
        ):
            case = get_case(actor, case_id, edit=True, lock=True)
            if public_source == "telegram":
                # The actor may have lost access while staging the file or waiting.
                case = get_case_for_verified_user(actor.pk, case_id, edit=True)
            previous = (
                model.objects.filter(
                    case=case, uploaded_by=actor, submission_id=submission_id
                ).first()
                if submission_id
                else None
            )
            instance = model(case=case, uploaded_by=actor, submission_id=submission_id)
            if public_source is not None:
                from socialmedia import captures

                if kind not in captures.KINDS or (
                    public_source == "telegram" and kind != "document"
                ):
                    raise ValueError("Unsupported public material.")
                hit = captures.lead(case, public_source)
            form = evidence_form(kind)(
                data,
                files,
                kind=kind,
                instance=instance,
                public_source=public_source,
            )
            if not form.is_valid():
                return EvidenceSubmission(form)
            if public_source == "telegram":
                try:
                    captures.validate_channel(form)
                except ValidationError as error:
                    form.add_error("file", error)
                    return EvidenceSubmission(form)
            if previous:
                if not _matches_original(previous, form, kind, submission_id):
                    return EvidenceSubmission(
                        form,
                        item=previous,
                        conflict=(
                            "This submission already saved different original "
                            "material. No changes were made."
                        ),
                    )
                changed = [
                    form.fields[name].label
                    for name in (*COMMON_FIELDS, *form.type_fields)
                    if getattr(previous, name) != getattr(form.instance, name)
                ]
                if (
                    public_source is not None
                    and not captures.PublicCapture.objects.filter(
                        case=case, **{kind: previous}, **captures.provenance(form, hit)
                    ).exists()
                ):
                    changed.append("public source or attribution")
                if changed:
                    return EvidenceSubmission(
                        form,
                        item=previous,
                        conflict=(
                            f"The saved details differ ({', '.join(changed)}). "
                            "No changes were made."
                        ),
                    )
                return EvidenceSubmission(form, item=previous)
            duplicates = duplicate_review(
                actor,
                case,
                kind,
                form.instance.sha256,
                data.get("duplicate_confirmation", ""),
            )
            if duplicates:
                return EvidenceSubmission(form, duplicates=duplicates)

            item = form.save()
            if kind == "vehicle-location":
                from geo.trip_processing import invalidate_vehicle_trips

                invalidate_vehicle_trips(actor, case, [item.vehicle_id])
            original = getattr(item, "file", None)
            if original:
                originals.append(original)
            if public_source is not None:
                captures.PublicCapture.objects.create(
                    case=case, **{kind: item}, **captures.provenance(form, hit)
                )
            attachment = None
            if kind in CALL_KINDS:
                attachment = save_call_content(
                    item, actor, form.cleaned_data, submission_id
                )
                if attachment and attachment.file:
                    originals.append(attachment.file)
            start_added_evidence_analysis(
                actor,
                case.pk,
                kind,
                item.pk,
                attachment_id=attachment.pk if attachment else None,
                new_call=kind in CALL_KINDS,
            )
            _log_evidence_change("evidence_retained", item)
    except OSError as exc:
        raise SubmissionUnavailable(form, storage=True) from exc
    except IntegrityError as exc:
        raise SubmissionConflict(
            "This submission could not be confirmed. Retry with the same submission ID."
        ) from exc
    except EvidenceCapacityError:
        raise
    except (AnalysisError, ValidationError, DatabaseError) as exc:
        raise SubmissionUnavailable(form) from exc
    return EvidenceSubmission(form, item=item, created=True)


def set_archive_attribution(item, actor, archived):
    item.is_archived = archived
    item.archive_changed_at = timezone.now()
    item.archive_changed_by = actor


def refresh_archive_derivatives(case, actor, kind, item):
    """Refresh dependent state after a real transition in the same transaction."""
    from core.case_search.indexing import evidence_archive_changed

    evidence_archive_changed(case, actor, kind, item.pk, archived=item.is_archived)
    if kind == "text-message":
        from phone.daily_tasks import wake_case_daily_analysis

        wake_case_daily_analysis(case.pk)
        if not item.is_archived and item.voice_note_id is None:
            from phone.message_lead_jobs import wake_message_lead_scan

            wake_message_lead_scan(case.pk, added_message=item.pk)
    if kind == "vehicle-location":
        from geo.trip_processing import invalidate_vehicle_trips

        invalidate_vehicle_trips(actor, case, [item.vehicle_id])

    _log_evidence_change(
        "evidence_archived" if item.is_archived else "evidence_restored", item
    )


@transaction.atomic
def set_evidence_archive(actor, case_id, kind, evidence_id, *, archived):
    case = get_case(actor, case_id, edit=True, lock=True)
    item = get_evidence(case, kind, evidence_id, lock=True)
    if item.is_archived != archived:
        set_archive_attribution(item, actor, archived)
        item.save(
            update_fields=("is_archived", "archive_changed_at", "archive_changed_by")
        )
        refresh_archive_derivatives(case, actor, kind, item)
    return case, item
