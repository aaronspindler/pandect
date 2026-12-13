"""Publish confirmed Instagram original files and transcripts as one case result."""

import hashlib
from collections import Counter
from itertools import batched
from pathlib import PurePosixPath
from tempfile import TemporaryFile
from uuid import UUID, uuid4, uuid5

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files import File
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import F
from django.http import Http404
from django.utils import timezone

from cases.models import Case
from cases.permissions import get_case_for_verified_user
from core.analysis.batch_submission import start_case_analysis
from core.analysis.errors import AnalysisError
from core.analysis.reprocessing import analysis_scope
from core.case_search.indexing import add_sources
from core.evidence.capacity import (
    check_media_disk_capacity,
    check_retained_media_capacity,
)
from core.storage import case_storage_key, open_private_file, verify_file_contents
from core.task_delivery import TaskStatus, task
from document.models import DocumentEvidence
from image.models import ImageEvidence
from people.models import Person
from phone.instagram_imports import (
    PUBLICATION_RECOVERY_DELAY,
    FileKind,
    ReviewState,
    _discard_review,
    checked_pages,
    publication_interrupted,
    read_page,
    review_files,
    review_snapshot,
)
from phone.instagram_parser import (
    PARSER_VERSION,
    InstagramImportError,
    validate_instagram_pages,
)
from phone.models import (
    CommunicationContext,
    InstagramReview,
    InstagramSource,
    InstagramStagedFile,
    InstagramThread,
    MessageImageAttachment,
    TextMessageEvidence,
)

READ_CHUNK_SIZE = 1024 * 1024
MAX_REPORTED_ISSUES = 50


def _locked_review(case_id, review_id):
    return (
        InstagramReview.objects.select_for_update()
        .select_related("case")
        .filter(case_id=case_id, pk=review_id)
        .first()
    )


@task(atomic_dispatch=True, log_target=("InstagramReview", "review_id"))
def expire_review(case_id, review_id):
    with transaction.atomic():
        if not Case.objects.select_for_update().filter(pk=case_id).exists():
            return
        review = _locked_review(case_id, review_id)
        if not review or review.expires_at > timezone.now():
            return
        if review.state in (ReviewState.DRAFT, ReviewState.FAILED) or (
            review.state == ReviewState.QUEUED and publication_interrupted(review)
        ):
            _discard_review(review, ReviewState.EXPIRED)
        elif (
            review.state == ReviewState.QUEUED
            and review.delivery.status == TaskStatus.RUNNING
        ):
            # A worker that just claimed a delivery may still be in its write phase.
            expire_review.using(
                run_after=timezone.now() + PUBLICATION_RECOVERY_DELAY
            ).enqueue(case_id, review_id)


def _retained_model(item):
    if item.kind == FileKind.SOURCE or item.details["type"] == "video":
        return DocumentEvidence
    return ImageEvidence


def _filename(item):
    return PurePosixPath(item.path).name


@transaction.atomic
def _plan_storage(case_id, review_id):
    if not Case.objects.select_for_update().filter(pk=case_id).exists():
        return
    review = _locked_review(case_id, review_id)
    if not review or review.state != ReviewState.QUEUED:
        return
    get_case_for_verified_user(review.requested_by_id, case_id, edit=True)
    candidates = list(review_files(review).filter(ready=True, permanent_key=""))
    for item in candidates:
        model = _retained_model(item)
        item.permanent_key = (
            f"evidence/cases/{review.case_id}/{model._meta.model_name}/{uuid4().hex}"
        )
    InstagramStagedFile.objects.bulk_update(candidates, ["permanent_key"])
    return review


def _storage_record(review, item):
    model = _retained_model(item)
    if not case_storage_key(
        item.permanent_key, review.case_id, model_name=model._meta.model_name
    ):
        raise InstagramImportError("A permanent evidence file could not be prepared.")
    return model(
        case_id=review.case_id,
        uploaded_by_id=review.requested_by_id,
        title=_filename(item),
        source="Instagram data export",
        source_description=item.path,
        file=item.permanent_key,
        original_filename=_filename(item),
        byte_size=item.byte_size,
        sha256=item.sha256,
        submission_id=item.pk,
    )


@transaction.atomic
def _copy_private_file(review, item):
    # Expiry, deletion and duplicate attempts must not race a private write.
    # Lock only the staging row and never take a case lock in this transaction.
    if (
        not review_files(review, lock=True)
        .filter(pk=item.pk, ready=True, permanent_key=item.permanent_key)
        .exists()
    ):
        raise InstagramImportError("The staged selection changed. Start a new review.")
    # Check after acquiring the file lock, including when it waited on a
    # replacement delivery. A review lock here would invert publication order.
    if not InstagramReview.objects.filter(
        pk=review.pk,
        case_id=review.case_id,
        requested_by_id=review.requested_by_id,
        state=ReviewState.QUEUED,
        delivery_id=review.delivery_id,
    ).exists():
        raise InstagramImportError("This import attempt is no longer current.")
    record = _storage_record(review, item)
    storage = record.file.storage
    with TemporaryFile() as spool:
        digest, size = hashlib.sha256(), 0
        with open_private_file(item, review.case_id) as original:
            while chunk := original.read(READ_CHUNK_SIZE):
                size += len(chunk)
                if size > item.byte_size:
                    raise InstagramImportError(
                        "A staged file no longer matches its checksum."
                    )
                spool.write(chunk)
                digest.update(chunk)
        if size != item.byte_size or digest.hexdigest() != item.sha256:
            raise InstagramImportError("A staged file no longer matches its checksum.")
        if storage.exists(item.permanent_key):
            try:
                verify_file_contents(record, review.case_id)
            except AnalysisError as error:
                if error.code != "source_changed":
                    raise InstagramImportError(
                        "The private copy could not be verified. Retry publication."
                    ) from error
                storage.delete(item.permanent_key)
            else:
                return
        check_media_disk_capacity(record)
        spool.seek(0)
        saved_name = storage.save(item.permanent_key, File(spool, name=_filename(item)))
        if saved_name != item.permanent_key:
            storage.delete(saved_name)
            raise InstagramImportError(
                "An original could not be saved. Retry publication."
            )
        try:
            verify_file_contents(record, review.case_id)
        except AnalysisError as error:
            raise InstagramImportError(
                "The private copy could not be verified."
            ) from error


def _retain_files(review, records):
    """Only the selected originals transfer from staging to retained evidence."""
    check_retained_media_capacity(records, DEFAULT_DB_ALIAS)
    for model, kind in ((DocumentEvidence, "document"), (ImageEvidence, "image")):
        batch = [record for record in records if isinstance(record, model)]
        if batch:
            model.objects.bulk_create(batch, batch_size=500)
            add_sources(review.case_id, kind, [record.pk for record in batch])
    # Deletion after commit still removes every unused permanent copy.
    review_files(review).filter(
        pk__in=[record.submission_id for record in records]
    ).update(permanent_key="")


def _retained_sources(review):
    if not review.retained_sources:
        return {}
    return {
        source.path: source
        for source in checked_pages(review.case, review.thread, review.retained_sources)
    }


def _select_sources(review, files):
    pages = [
        read_page(
            review.case_id,
            source.document,
            path=source.path,
            digest=source.document.sha256,
        )
        for source in _retained_sources(review).values()
    ]
    for item in files.values():
        if item.kind == FileKind.SOURCE:
            pages.append(
                read_page(review.case_id, item, path=item.path, digest=item.sha256)
            )
    return validate_instagram_pages(pages)


def _existing_contexts(review):
    if not review.thread_id:
        return {}
    return {
        (row.source_document_id, row.source_row): row
        for row in CommunicationContext.objects.filter(
            case=review.case,
            source_document__instagram_source__thread=review.thread,
            source_document__case=review.case,
            source_sha256=F("source_document__sha256"),
            message__case=review.case,
        ).select_related("message")
    }


def _existing_attachments(contexts, case_id):
    observed, files = {}, {}
    for occurrence in MessageImageAttachment.objects.filter(
        context_id__in=[row.pk for row in contexts.values()]
    ).select_related("image", "document", "audio"):
        record = occurrence.evidence
        if record.case_id != case_id:
            raise InstagramImportError("A retained attachment is outside this case.")
        previous = files.setdefault(occurrence.path, record)
        if previous.pk != record.pk:
            raise InstagramImportError(
                "A retained attachment path has conflicting evidence."
            )
        observed[occurrence.context_id, occurrence.part] = occurrence
    return observed, files


def _resolve_people(review, labels):
    choices = review.confirmation["people"]
    existing = Person.objects.filter(
        case=review.case,
        pk__in=[choice["id"] for choice in choices.values() if "name" not in choice],
    ).in_bulk()
    people = {}
    for label in sorted(labels):
        choice = choices[label]
        key = UUID(choice["id"])
        if "name" in choice:
            person = Person(case=review.case, pk=key, first_name=choice["name"])
            person.full_clean()
            person.save(force_insert=True)
        else:
            person = existing.get(key)
            if person is None:
                raise InstagramImportError(
                    "A selected case person is no longer available."
                )
        people[label] = person
    return people


def _attachment_issues(row, supplied):
    for attachment in row.attachments:
        if attachment.issue:
            yield f"{attachment.pointer}: {attachment.issue}"
        elif attachment.path not in supplied:
            yield f"{attachment.pointer}: missing {attachment.path}"


def _queue_publication_checks(review, messages, image_ids):
    if messages:
        from phone.daily_tasks import wake_case_daily_analysis
        from phone.message_lead_jobs import wake_message_lead_scan

        wake_case_daily_analysis(review.case_id)
        earliest = min(messages, key=lambda message: (message.created_at, message.pk))
        wake_message_lead_scan(review.case_id, added_message=earliest.pk)
    if image_ids:
        # Freeze the same routes as an individual upload. Preparation pages
        # through these exact new photos, excluding reused attachment paths.
        scope = {"type": "added", "kinds": ["image"]} | analysis_scope(
            review.case, ["image"]
        )
        for index, group in enumerate(batched(image_ids, 500, strict=False)):
            start_case_analysis(
                review.requested_by,
                review.case_id,
                submission_id=uuid5(review.pk, f"instagram-images:{index}"),
                automatic=True,
                scope=scope | {"image_ids": list(group)},
            )


def _prepare_rows(review, sources, pages, snapshot, contexts, supplied):
    issues = Counter(
        {
            issue: 1
            for issue in snapshot["issues"]
            if issue.startswith(("Source page missing", "Reported participants differ"))
        }
    )
    choices = review.confirmation["people"]
    ready, labels = [], set()
    omitted, missing = 0, 0
    for page in pages:
        source = sources[page.path]
        for row in page.messages:
            previous = contexts.get((source.document_id, row.source_row))
            if previous and previous.message.is_archived:
                omitted += 1
                issues["An archived message was left in the archive."] += 1
                continue
            attachments = [
                item
                for item in row.attachments
                if not item.issue and item.path in supplied
            ]
            media_issues = list(_attachment_issues(row, supplied))
            for reason in media_issues:
                missing += 1
                if len(issues) < MAX_REPORTED_ISSUES:
                    issues[f"{PurePosixPath(page.path).name} {reason}"] += 1
            recipient = ""
            if not snapshot["is_group"]:
                other = [
                    person
                    for person in snapshot["participants"]
                    if person != row.sender
                ]
                if len(other) == 1:
                    recipient = other[0]
            if (
                row.issue
                or row.sender not in choices
                or (not snapshot["is_group"] and recipient not in choices)
                or (not row.text and not attachments)
            ):
                omitted += 1
                reason = row.issue or (
                    "A required participant was unresolved."
                    if row.sender not in choices
                    or not snapshot["is_group"]
                    and recipient not in choices
                    else "An attachment-only message had no available files."
                )
                if len(issues) < MAX_REPORTED_ISSUES:
                    issues[
                        f"{PurePosixPath(page.path).name} {row.pointer}: {reason}"
                    ] += 1
                continue
            group_source = source.document_id if snapshot["is_group"] else None
            if previous and (
                previous.message.group_source_id != group_source
                or str(previous.message.sender_id) != choices[row.sender]["id"]
                or (
                    recipient
                    and str(previous.message.recipient_id) != choices[recipient]["id"]
                )
            ):
                raise InstagramImportError(
                    "A retained message has a different participant mapping."
                )
            ready.append(
                (page, source, row, previous, recipient, attachments, group_source)
            )
            labels.add(row.sender)
            if recipient:
                labels.add(recipient)

    return (
        ready,
        labels,
        {
            "omitted": omitted,
            "missing": missing,
            "issues": list(issues)[:MAX_REPORTED_ISSUES],
        },
    )


def _publish_rows(review, thread, pages, files, snapshot):
    sources = _retained_sources(review)
    new_sources, originals = [], []
    for page in pages:
        if page.path in sources:
            continue
        record = _storage_record(review, files[page.path])
        originals.append(record)
        sources[page.path] = InstagramSource(
            thread=thread, document=record, page_number=page.number, path=page.path
        )
        new_sources.append(sources[page.path])
    contexts = _existing_contexts(review)
    observed, material = _existing_attachments(contexts, review.case_id)
    supplied = material.keys() | {
        path for path, item in files.items() if item.kind == FileKind.MEDIA
    }
    ready, labels, result = _prepare_rows(
        review, sources, pages, snapshot, contexts, supplied
    )
    people = _resolve_people(review, labels)
    messages, new_contexts, occurrences, image_ids = [], [], [], []
    reused = 0
    for page, source, row, context, recipient, attachments, group_source in ready:
        if context is None:
            message, context = _new_message(
                review, page, source, row, people, recipient, group_source
            )
            messages.append(message)
            new_contexts.append(context)
        else:
            reused += 1
        for attachment in attachments:
            old = observed.get((context.pk, attachment.part))
            if old:
                if old.path != attachment.path:
                    raise InstagramImportError(
                        "A retained attachment no longer matches this review."
                    )
                continue
            record = material.get(attachment.path)
            staged = files.get(attachment.path)
            if record is None:
                record = material[attachment.path] = _storage_record(review, staged)
                originals.append(record)
                if attachment.kind == "image":
                    image_ids.append(str(record.pk))
            elif staged and staged.sha256 != record.sha256:
                raise InstagramImportError(
                    "A supplied file conflicts with a retained attachment."
                )
            fields = (
                {"image": record}
                if attachment.kind == "image"
                else {"document": record}
            )
            occurrences.append(
                MessageImageAttachment(
                    context=context,
                    part=attachment.part,
                    path=attachment.path,
                    kind="photo" if attachment.kind == "image" else "video",
                    **fields,
                )
            )
    _retain_files(review, originals)
    InstagramSource.objects.bulk_create(new_sources)
    TextMessageEvidence.objects.bulk_create(messages, batch_size=500)
    CommunicationContext.objects.bulk_create(new_contexts, batch_size=500)
    MessageImageAttachment.objects.bulk_create(occurrences, batch_size=500)
    add_sources(review.case_id, "message", [message.pk for message in messages])
    _queue_publication_checks(review, messages, image_ids)
    return result | {
        "published": len(messages),
        "reused": reused,
        "attachments": len(occurrences),
    }


def _new_message(review, page, source, row, people, recipient, group_source):
    anchor = uuid5(source.document_id, f"{PARSER_VERSION}:{row.source_row}")
    message = TextMessageEvidence(
        case=review.case,
        uploaded_by_id=review.requested_by_id,
        title=f"Instagram message · page {page.number}, message {row.source_row}",
        source="Instagram data export",
        source_description=f"{source.path} {row.pointer}",
        body=row.text,
        sender=people[row.sender],
        recipient=people.get(recipient),
        group_source_id=group_source,
        occurred_at=row.occurred_at,
        submission_id=anchor,
        image_source_anchor=anchor if not row.text else None,
    )
    message._prepare_original()
    occurred_at = row.occurred_at.isoformat() if row.occurred_at is not None else ""
    context = CommunicationContext(
        case=review.case,
        message=message,
        primary_message=message,
        source_document=source.document,
        source_sha256=source.document.sha256,
        source_row=row.source_row,
        source_start=row.source_row - 1,
        source_end=row.source_row,
        parser_version=PARSER_VERSION,
        timezone="UTC",
        raw_sender=row.sender,
        raw_recipient=recipient,
        raw_timestamp=str(row.timestamp_ms) if row.timestamp_ms is not None else "",
        native_thread_id=page.thread_path[:255],
        participants=list(page.participants),
        account_identifiers={"service": "Instagram"},
        attachments=[
            {
                "part": item.part,
                "kind": item.kind,
                "path": item.path,
                "json_pointer": item.pointer,
            }
            for item in row.attachments
        ],
        source_context={
            "json_pointer": row.pointer,
            "display_text_repaired": row.text_repaired,
            "raw_fields": {"Message Date": occurred_at},
        },
    )
    return message, context


def _review_inputs(review, *, lock=False):
    files = review_files(review, lock=lock)
    snapshot = review_snapshot(review, files=files)
    if (
        not snapshot["manifest"]
        or snapshot["manifest"] != review.confirmation.get("manifest")
        or review.confirmation.get("parser") != PARSER_VERSION
    ):
        raise InstagramImportError("The confirmed source selection changed.")
    return snapshot, {item.path: item for item in files}


def _file_revision(files):
    return {
        path: (
            item.pk,
            item.kind,
            item.sha256,
            item.byte_size,
            item.file.name,
            item.permanent_key,
        )
        for path, item in files.items()
    }


@transaction.atomic
def _publish(prepared, pages, revision):
    case_id = prepared.case_id
    if not Case.objects.select_for_update().filter(pk=case_id).exists():
        return
    review = _locked_review(case_id, prepared.pk)
    if (
        not review
        or review.state != ReviewState.QUEUED
        or review.delivery_id != prepared.delivery_id
    ):
        return
    get_case_for_verified_user(review.requested_by_id, case_id, edit=True)
    snapshot, files = _review_inputs(review, lock=True)
    if (
        review.requested_by_id != prepared.requested_by_id
        or review.thread_id != prepared.thread_id
        or review.confirmation != prepared.confirmation
        or review.retained_sources != prepared.retained_sources
        or revision != _file_revision(files)
    ):
        raise InstagramImportError(
            "The confirmed selection changed. Start a new review."
        )
    thread = review.thread or InstagramThread.objects.create(
        case=review.case,
        title=pages[0].title or "Instagram conversation",
        thread_path=pages[0].thread_path,
    )
    if thread.case_id != review.case_id:
        raise InstagramImportError("The retained conversation is outside this case.")
    result = _publish_rows(review, thread, pages, files, snapshot)
    review.thread = thread
    review.result = result
    review.retained_sources = []
    review.state = ReviewState.COMPLETE
    # Keep only the digest used to recognize a repeated acknowledgement.
    review.confirmation = {"manifest": review.confirmation["manifest"]}
    review.save(
        update_fields=["thread", "result", "retained_sources", "state", "confirmation"]
    )
    review.files.all().delete()
    return result["published"]


@task(log_target=("InstagramReview", "review_id"))
def publish_review(case_id, review_id):
    prepared = None
    try:
        prepared = _plan_storage(case_id, review_id)
        if not prepared:
            return
        _, files = _review_inputs(prepared)
        pages = _select_sources(prepared, files)
        for item in files.values():
            _copy_private_file(prepared, item)
        return _publish(prepared, pages, _file_revision(files))
    except (
        InstagramImportError,
        ValidationError,
        PermissionDenied,
        Http404,
        OSError,
    ) as error:
        if isinstance(error, InstagramImportError):
            message = str(error)
        elif isinstance(error, (PermissionDenied, Http404)):
            message = "Case edit access is no longer available."
        elif isinstance(error, ValidationError):
            message = error.messages[0]
        else:
            message = "Private storage is unavailable. Retry publication."
        with transaction.atomic():
            if not Case.objects.select_for_update().filter(pk=case_id).exists():
                return
            review = _locked_review(case_id, review_id)
            if (
                review
                and review.state == ReviewState.QUEUED
                and (not prepared or prepared.delivery_id == review.delivery_id)
            ):
                if review.expires_at <= timezone.now():
                    _discard_review(review, ReviewState.EXPIRED)
                else:
                    review.state = ReviewState.FAILED
                    review.result = {"error": message}
                    review.save(update_fields=["state", "result"])
        return None
