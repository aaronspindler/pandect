"""Case-scoped review and private uploads for Instagram conversations."""

import hashlib
from collections import Counter
from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from django.db.models.fields.json import KT, KeyTransform
from django.db.models.functions import Coalesce
from django.http import Http404
from django.utils import timezone

from cases.permissions import get_case
from core.evidence.capacity import (
    MEDIA_LIMITS,
    EvidenceCapacityError,
    check_message_attachment_capacity,
)
from core.storage import (
    canonical_bytes,
    open_private_file,
    original_upload_path,
    private_file,
    staged_file_upload,
)
from core.task_delivery import TaskStatus
from people.models import Person
from phone.instagram_parser import (
    MAX_ATTACHMENTS,
    MAX_LABELS,
    MAX_MESSAGES,
    MAX_PAGE_BYTES,
    MAX_PAGES,
    MAX_PATH_BYTES,
    MAX_THREAD_BYTES,
    PARSER_VERSION,
    InstagramImportError,
    instagram_page_gaps,
    instagram_page_path,
    parse_instagram_page,
)
from phone.message_import_files import recognized_attachment, upload_matches_path
from phone.models import CommunicationContext, InstagramReview, InstagramStagedFile

SOURCE_LIMIT = MAX_PAGE_BYTES
MEDIA_LIMIT = settings.PANDECT_MAX_FILE_BYTES
REVIEW_LIFETIME = timedelta(hours=24)
PUBLICATION_RECOVERY_DELAY = timedelta(minutes=45)
MAX_DRAFTS = 64
MAX_REVIEW_BYTES = MEDIA_LIMITS[0][0]
MAX_PREVIEW_ISSUES = 50

ReviewState = InstagramReview.State
FileKind = InstagramStagedFile.Kind


def get_review(case, actor, review_id, *, lock=False):
    get_case(actor, case.pk, edit=True, lock=lock)
    reviews = InstagramReview.objects.filter(case=case, requested_by=actor)
    if lock:
        reviews = reviews.select_for_update()
    try:
        return reviews.get(pk=review_id)
    except InstagramReview.DoesNotExist as exc:
        raise Http404("Instagram review not found.") from exc


def _require_draft(review):
    if review.state != ReviewState.DRAFT or review.expires_at <= timezone.now():
        raise InstagramImportError("This review has closed. Start a fresh upload.")


def read_page(case_id, item, *, path, digest):
    try:
        with open_private_file(item, case_id) as original:
            raw = original.read(SOURCE_LIMIT + 1)
    except OSError as exc:
        raise InstagramImportError("A source page is unavailable.") from exc
    if len(raw) > SOURCE_LIMIT or hashlib.sha256(raw).hexdigest() != digest:
        raise InstagramImportError("A source page no longer matches its checksum.")
    return parse_instagram_page(raw, path)


def _page_summary(page):
    issues = Counter(page.warnings)
    paths = {}
    attachment_count = 0
    for message in page.messages:
        if message.issue:
            issues[message.issue] += 1
        if message.time_issue:
            issues[message.time_issue] += 1
        for attachment in message.attachments:
            attachment_count += 1
            if attachment.issue:
                issues[attachment.issue] += 1
            else:
                paths.setdefault(attachment.path, [])
                if attachment.kind not in paths[attachment.path]:
                    paths[attachment.path].append(attachment.kind)
    return {
        "number": page.number,
        "thread": page.thread_path,
        "title": page.title,
        "roster": list(page.participants),
        "senders": sorted({row.sender for row in page.messages if not row.issue}),
        "reported_senders": sorted({row.sender for row in page.messages if row.sender}),
        "messages": len(page.messages),
        "attachments": attachment_count,
        "paths": paths,
        "issues": dict(issues),
    }


def _retained_pages(case, thread):
    sources = list(
        thread.sources.filter(thread__case=case, document__case=case).select_related(
            "document"
        )[: MAX_PAGES + 1]
    )
    if not sources:
        raise InstagramImportError("This conversation has no retained source pages.")
    if any(source.document.is_archived for source in sources):
        raise InstagramImportError(
            "Restore the original source pages before adding attachments."
        )
    if (
        len(sources) > MAX_PAGES
        or sum(source.document.byte_size for source in sources) > MAX_THREAD_BYTES
    ):
        raise InstagramImportError("This conversation exceeds the source page limit.")
    return sources


def _page_identity(source):
    return {
        "document": str(source.document_id),
        "path": source.path,
        "sha256": source.document.sha256,
        "size": source.document.byte_size,
    }


def checked_pages(case, thread, entries):
    pages = _retained_pages(case, thread)
    expected = [
        {key: entry.get(key) for key in ("document", "path", "sha256", "size")}
        for entry in entries
    ]
    if [_page_identity(source) for source in pages] != expected:
        raise InstagramImportError("A retained source page changed or was archived.")
    return pages


def _submitted_review(case, actor, thread, submission_id):
    review = InstagramReview.objects.filter(pk=submission_id).first()
    if review is not None:
        if (review.case_id, review.requested_by_id) != (case.pk, actor.pk):
            raise Http404
        if review.state != ReviewState.COMPLETE and review.thread_id != (
            thread.pk if thread else None
        ):
            raise InstagramImportError("Start a new review for this conversation.")
    return review


def create_review(case, actor, *, thread=None, submission_id=None):
    from phone.instagram_publication import expire_review

    submission_id = submission_id or uuid4()
    entries = []
    if thread:
        get_case(actor, case.pk, edit=True)
        if thread.case_id != case.pk:
            raise Http404
        if review := _submitted_review(case, actor, thread, submission_id):
            return review
        # Read and parse originals before taking the case lock.
        for source in _retained_pages(case, thread):
            page = read_page(
                case.pk,
                source.document,
                path=source.path,
                digest=source.document.sha256,
            )
            entries.append(_page_identity(source) | {"details": _page_summary(page)})
    with transaction.atomic():
        get_case(actor, case.pk, edit=True, lock=True)
        if review := _submitted_review(case, actor, thread, submission_id):
            return review
        if thread:
            checked_pages(case, thread, entries)
        active = InstagramReview.objects.filter(
            case=case,
            requested_by=actor,
            state=ReviewState.DRAFT,
            expires_at__gt=timezone.now(),
        ).count()
        if active >= MAX_DRAFTS:
            raise InstagramImportError(
                "Cancel an earlier review before starting another."
            )
        review = InstagramReview.objects.create(
            pk=submission_id,
            case=case,
            requested_by=actor,
            thread=thread,
            retained_sources=entries,
            expires_at=timezone.now() + REVIEW_LIFETIME,
        )
        expire_review.using(run_after=review.expires_at).enqueue(
            str(case.pk), str(review.pk)
        )
    return review


def _source_entries(review, files):
    return sorted(
        review.retained_sources
        + [
            {
                "path": item.path,
                "sha256": item.sha256,
                "size": item.byte_size,
                "details": item.details,
            }
            for item in files
            if item.ready and item.kind == FileKind.SOURCE
        ],
        key=lambda item: (item["details"]["number"], item["path"]),
    )


def _page_issues(entries):
    pages = [item["details"] for item in entries]
    numbers = [page["number"] for page in pages]
    errors = []
    issues = Counter()
    if len(set(numbers)) < len(numbers):
        errors.append("More than one file claims the same source page number.")
    if (
        len(
            {
                (page["thread"], entry["path"].rpartition("/")[0])
                for entry, page in zip(entries, pages, strict=True)
            }
        )
        > 1
    ):
        errors.append("Select source pages from just one Instagram conversation.")
    if (
        len(pages) > MAX_PAGES
        or sum(item["size"] for item in entries) > MAX_THREAD_BYTES
    ):
        errors.append("This conversation exceeds the source page limit.")
    for page in pages:
        issues.update(page["issues"])
    for start, end in instagram_page_gaps(numbers):
        detail = str(start) if start == end else f"{start}–{end}"
        issues[f"Source page missing from the selected set ({detail})."] += 1
    if len({tuple(sorted(page["roster"])) for page in pages}) > 1:
        issues["Reported participants differ between source pages."] += 1
    return errors, issues


def _mapped_people(review):
    mappings = {}
    if review.thread_id and review.retained_sources:
        scopes = CommunicationContext.objects.filter(
            case_id=review.case_id,
            source_document__instagram_source__thread_id=review.thread_id,
        ).values_list(
            "raw_sender", "message__sender_id", "raw_recipient", "message__recipient_id"
        )
        for sender, sender_id, recipient, recipient_id in scopes.iterator():
            mappings[sender] = str(sender_id)
            if recipient and recipient_id:
                mappings[recipient] = str(recipient_id)
    return mappings


def _retained_media(review, *, path=None):
    if not review.thread_id or not review.retained_sources:
        return {}
    from phone.models import MessageImageAttachment

    # An occurrence may be absent even if another occurrence references this path.
    # The result shows what's available, while publication still checks each edge.
    files = MessageImageAttachment.objects.filter(
        Q(image__case_id=review.case_id) | Q(document__case_id=review.case_id),
        context__case_id=review.case_id,
        context__source_document__instagram_source__thread_id=review.thread_id,
    )
    if path is not None:
        files = files.filter(path=path)
    return dict(
        files.values_list("path", Coalesce("image__sha256", "document__sha256"))
    )


def review_files(review, *, lock=False):
    files = review.files.filter(
        case_id=review.case_id, uploaded_by_id=review.requested_by_id
    )
    return files.select_for_update() if lock else files


def review_snapshot(review, *, files=None):
    if files is None:
        files = review_files(review)
    entries = _source_entries(review, files)
    pages = [item["details"] for item in entries]
    errors, issues = _page_issues(entries)
    roster = {label for page in pages for label in page["roster"]}
    senders = {label for page in pages for label in page["senders"]}
    reported = {label for page in pages for label in page["reported_senders"]}
    is_group = len(roster | senders) > 2 or any(
        len(page["roster"]) > 2 for page in pages
    )
    participants = sorted(senders if is_group else roster | senders)
    paths = {}
    total_messages = sum(page["messages"] for page in pages)
    total_attachments = sum(page["attachments"] for page in pages)
    if total_messages > MAX_MESSAGES or total_attachments > MAX_ATTACHMENTS:
        errors.append("This conversation exceeds the message or attachment limit.")
    if len(roster | reported) > MAX_LABELS:
        errors.append("This conversation exceeds the participant limit.")
    for page in pages:
        for path, kinds in page["paths"].items():
            paths.setdefault(path, set()).update(kinds)
    if any(len(kinds) != 1 for kinds in paths.values()):
        errors.append("An attachment path was reported as more than one type.")
    received = {
        item.path for item in files if item.ready and item.kind == FileKind.MEDIA
    }
    retained = _retained_media(review)
    attachments = [
        {
            "path": path,
            "kind": next(iter(kinds)),
            "received": path in received or path in retained,
        }
        for path, kinds in sorted(paths.items())
        if len(kinds) == 1
    ]
    digest = ""
    if pages and not errors and all(item.ready for item in files):
        digest = hashlib.sha256(
            canonical_bytes(
                {
                    "parser": PARSER_VERSION,
                    "sources": [
                        (item["path"], item["sha256"], item.get("document"))
                        for item in entries
                    ],
                    "files": sorted(
                        (item.path, item.sha256)
                        for item in files
                        if item.kind == FileKind.MEDIA
                    ),
                }
            )
        ).hexdigest()
    return {
        "sources": [item["path"] for item in entries],
        "source_digests": {item["path"]: item["sha256"] for item in entries},
        "attachments": attachments,
        "participants": participants,
        "people": _mapped_people(review),
        "manifest": digest,
        "message_count": total_messages,
        "errors": errors,
        "issues": [
            f"{reason} ({count})" if count > 1 else reason
            for reason, count in list(issues.items())[:MAX_PREVIEW_ISSUES]
        ],
        "is_group": is_group,
        "title": pages[0]["title"] if pages else "",
    }


def _media_metadata(review, path, upload, digest):
    page_matches = (
        review.files.filter(
            case_id=review.case_id,
            uploaded_by_id=review.requested_by_id,
            kind=FileKind.SOURCE,
            ready=True,
        )
        .alias(paths=KeyTransform("paths", "details"))
        .filter(paths__has_key=path)
        .values_list(KeyTransform(path, "paths"), flat=True)
    )
    kinds = {media_kind for match in page_matches for media_kind in match}
    for source in review.retained_sources:
        kinds.update(source["details"]["paths"].get(path, ()))
    if len(kinds) != 1:
        raise InstagramImportError(
            "This path is not expected by the selected source pages."
        )
    expected_kind = kinds.pop()
    retained = _retained_media(review, path=path).get(path)
    if retained and digest != retained:
        raise InstagramImportError("The file differs from the retained attachment.")
    if not recognized_attachment(upload, expected_kind):
        raise InstagramImportError(
            "The file does not match the reported attachment type."
        )
    return {"type": expected_kind}


@transaction.atomic
def _reserve_upload(staged, upload):
    review = get_review(staged.case, staged.uploaded_by, staged.review_id, lock=True)
    _require_draft(review)
    previous = review.files.filter(path=staged.path).first()
    if previous:
        if (
            previous.sha256 != staged.sha256
            or previous.kind != staged.kind
            or previous.byte_size != staged.byte_size
        ):
            raise InstagramImportError(
                "Different bytes were already supplied for this path."
            )
        return previous
    usage = review.files.aggregate(size=Sum("byte_size", default=0))
    if usage["size"] + staged.byte_size > MAX_REVIEW_BYTES:
        raise InstagramImportError("This review exceeds the private staging limit.")
    if staged.kind == FileKind.SOURCE:
        if review.thread_id:
            raise InstagramImportError(
                "This review uses already retained source pages."
            )
        sources = review.files.filter(kind=FileKind.SOURCE).aggregate(
            size=Sum("byte_size", default=0), count=Count("id")
        )
        if (
            sources["size"] + staged.byte_size > MAX_THREAD_BYTES
            or sources["count"] >= MAX_PAGES
        ):
            raise InstagramImportError(
                "This conversation exceeds the source page limit."
            )
    else:
        staged.details = _media_metadata(review, staged.path, upload, staged.sha256)
    staged.review = review
    staged.file.name = original_upload_path(staged, "")
    try:
        check_message_attachment_capacity(staged, DEFAULT_DB_ALIAS)
    except EvidenceCapacityError as exc:
        raise InstagramImportError(exc.messages[0]) from exc
    staged.save(force_insert=True)
    return staged


@transaction.atomic
def _write_upload(case, actor, reserved, upload):
    # Expiry, cancellation and duplicate writes wait on this file alone.
    # Never acquire the case or review lock while holding a staging row.
    staged = (
        review_files(reserved.review, lock=True)
        .filter(pk=reserved.pk, file=reserved.file.name, sha256=reserved.sha256)
        .first()
    )
    _require_draft(get_review(case, actor, reserved.review_id))
    if not staged:
        raise InstagramImportError("The staged selection changed. Start a new review.")
    if staged.ready:
        return staged
    try:
        original = private_file(staged, case.pk)
        if original.storage.exists(original.name):
            original.storage.delete(original.name)
        upload.seek(0)
        written = original.storage.save(original.name, upload)
        if written != original.name:
            original.storage.delete(written)
            raise OSError("Reserved private key was not used.")
    except OSError as exc:
        raise InstagramImportError(
            "The private upload could not be saved. Retry it."
        ) from exc
    # A failed check leaves the private key reserved for retry or expiry cleanup.
    _require_draft(get_review(case, actor, reserved.review_id))
    staged.ready = True
    staged.save(update_fields=["ready"])
    return staged


def stage_upload(case, actor, review_id, *, path, kind, upload):
    if kind not in FileKind.values:
        raise InstagramImportError("Choose a source page or an expected attachment.")
    if kind == FileKind.SOURCE:
        path = instagram_page_path(path)
    elif not isinstance(path, str) or len(path) > MAX_PATH_BYTES:
        raise InstagramImportError("Choose an expected attachment path.")
    limit = (
        min(settings.PANDECT_MAX_FILE_BYTES, SOURCE_LIMIT)
        if kind == FileKind.SOURCE
        else MEDIA_LIMIT
    )
    with staged_file_upload(upload, limit=limit) as measured:
        if measured is None or not 0 < measured[1] <= limit:
            raise InstagramImportError(
                "Supply a nonempty file within the upload limit."
            )
        if not upload_matches_path(upload, path):
            raise InstagramImportError(
                "Choose the file with the exact name shown in the export path."
            )
        digest, size = measured
        staged = InstagramStagedFile(
            review_id=review_id,
            case=case,
            uploaded_by=actor,
            path=path,
            kind=kind,
            sha256=digest,
            byte_size=size,
        )
        if kind == FileKind.SOURCE:
            _require_draft(get_review(case, actor, review_id))
            upload.seek(0)
            staged.details = _page_summary(
                parse_instagram_page(upload.read(SOURCE_LIMIT + 1), path)
            )
        staged = _reserve_upload(staged, upload)
        if staged.ready:
            return staged
        return _write_upload(case, actor, staged, upload)


def _confirm_people(case, snapshot, people):
    if not isinstance(people, dict) or set(people) - set(snapshot["participants"]):
        raise InstagramImportError("Review the current participant list again.")
    choices = {}
    for label, value in people.items():
        if not value:
            continue
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            name = value["name"].strip()
            if not 0 < len(name) <= 150 or "\x00" in name:
                raise InstagramImportError("Enter a name of up to 150 characters.")
            choices[label] = {"name": name, "id": str(uuid4())}
        else:
            try:
                choices[label] = {"id": str(UUID(str(value)))}
            except ValueError as exc:
                raise InstagramImportError("Choose a person in this case.") from exc
    existing = {choice["id"] for choice in choices.values() if "name" not in choice}
    if Person.objects.filter(case=case, pk__in=existing).count() != len(existing):
        raise InstagramImportError("Choose people in this case.")
    for label, identifier in snapshot["people"].items():
        if label in choices and choices[label]["id"] != identifier:
            raise InstagramImportError(
                "The retained sender mapping cannot be replaced."
            )
        choices.setdefault(label, {"id": identifier})
    if len({choice["id"] for choice in choices.values()}) != len(choices):
        raise InstagramImportError(
            "Choose a different case person for each participant."
        )
    return choices


@transaction.atomic
def confirm_review(case, actor, review_id, *, manifest, people):
    from phone.instagram_publication import publish_review

    review = get_review(case, actor, review_id, lock=True)
    if (
        review.state in (ReviewState.QUEUED, ReviewState.COMPLETE)
        and review.confirmation.get("manifest") == manifest
    ):
        return review
    _require_draft(review)
    snapshot = review_snapshot(review)
    if not manifest or manifest != snapshot["manifest"]:
        raise InstagramImportError("The source selection changed. Review it again.")
    review.confirmation = {
        "manifest": manifest,
        "people": _confirm_people(case, snapshot, people),
        "parser": PARSER_VERSION,
    }
    review.state = ReviewState.QUEUED
    review.delivery = publish_review.enqueue(str(case.pk), str(review.pk))
    review.save(update_fields=["confirmation", "state", "delivery"])
    return review


@transaction.atomic
def cancel_review(case, actor, review_id):
    review = get_review(case, actor, review_id, lock=True)
    _require_draft(review)
    _discard_review(review, ReviewState.CANCELLED)
    return review


def _discard_review(review, state):
    review.state = state
    review.confirmation = {}
    review.retained_sources = []
    review.result = {}
    review.save(update_fields=["state", "confirmation", "retained_sources", "result"])
    review.files.all().delete()


@transaction.atomic
def retry_review(case, actor, review_id):
    from phone.instagram_publication import publish_review

    review = get_review(case, actor, review_id, lock=True)
    if review.expires_at <= timezone.now():
        raise InstagramImportError(
            "Start a fresh upload to review this conversation again."
        )
    if not publication_can_retry(review):
        if review.state in (ReviewState.QUEUED, ReviewState.COMPLETE):
            return review
        raise InstagramImportError("Start a new review to import this conversation.")
    review.state = ReviewState.QUEUED
    review.delivery = publish_review.enqueue(str(case.pk), str(review.pk))
    review.save(update_fields=["state", "delivery"])
    return review


def publication_can_retry(review):
    if review.expires_at <= timezone.now():
        return False
    if review.state == ReviewState.FAILED:
        return True
    if review.state != ReviewState.QUEUED:
        return False
    return publication_interrupted(review)


def interrupted_publications():
    """Match queued reviews with no live delivery, as in publication_interrupted."""
    return Q(state=ReviewState.QUEUED) & (
        Q(delivery__isnull=True)
        | Q(delivery__status=TaskStatus.FAILED)
        | Q(
            delivery__status=TaskStatus.RUNNING,
            delivery__started_at__lte=timezone.now() - PUBLICATION_RECOVERY_DELAY,
        )
    )


def investigator_reviews(case, actor):
    """List this editor's work without loading manifests or opening private files."""
    pages = InstagramStagedFile.objects.filter(
        review_id=OuterRef("pk"),
        case=case,
        uploaded_by=actor,
        ready=True,
        kind=FileKind.SOURCE,
    ).order_by("path")
    return (
        InstagramReview.objects.filter(case=case, requested_by=actor)
        .filter(Q(thread__isnull=True) | Q(thread__case=case))
        .annotate(
            interrupted=Coalesce(interrupted_publications(), False),
            source_title=Subquery(pages.values(title=KT("details__title"))[:1]),
        )
        .filter(
            Q(state=ReviewState.COMPLETE, thread__isnull=False)
            | Q(state=ReviewState.QUEUED, interrupted=False)
            | Q(
                state__in=(ReviewState.DRAFT, ReviewState.FAILED, ReviewState.QUEUED),
                expires_at__gt=timezone.now(),
            )
        )
        .defer("retained_sources", "confirmation", "result")
        .select_related("thread")
        .order_by("-created_at", "pk")
    )


def publication_interrupted(review):
    delivery = review.delivery
    return (
        delivery is None
        or delivery.status == TaskStatus.FAILED
        or (
            delivery.status == TaskStatus.RUNNING
            and delivery.started_at is not None
            and delivery.started_at <= timezone.now() - PUBLICATION_RECOVERY_DELAY
        )
    )
