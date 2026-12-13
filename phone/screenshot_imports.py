"""Transactional screenshot intake, review, and publication."""

from contextlib import ExitStack
from datetime import date, datetime
from uuid import UUID, uuid5

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import F, Q, UUIDField
from django.db.models.expressions import RawSQL
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from cases.external import external_services_allowed
from cases.permissions import get_case
from core.analysis.batch_submission import start_case_analysis
from core.analysis.errors import AnalysisError
from core.analysis.execution import case_grant_revision, snapshot_execution
from core.analysis.reprocessing import analysis_scope
from core.analysis.services import start_run
from core.analysis.sources import Source
from core.case_search.indexing import add_sources
from core.evidence.queries import scoped_evidence
from core.evidence.retention import duplicate_review
from core.evidence.types import FILE_KINDS
from core.evidence.uploads import screenshot_batch_limit, screenshot_file_limit
from core.models import AnalysisRun, CaseAnalysisBatch
from core.parsers import read_source
from core.storage import (
    retain_uploaded_originals,
    staged_file_upload,
    storage_identity,
    verify_file_contents,
)
from image.models import ImageEvidence
from phone.analysis.screenshot_messages import OPERATION, screenshot_limit
from phone.message_groups import attach_message_match, resolve_message_match
from phone.models import TextMessageEvidence
from phone.screenshot_matches import require_current_comparison
from phone.screenshot_models import (
    SCREENSHOT_APPS,
    ScreenshotImportReview,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
)
from phone.screenshot_review import (
    SIDES,
    candidate_rows,
    chosen_person,
    edit_row,
    matched_groups,
    overlap_pair,
    project,
)

REVIEWABLE = {"complete", "partial", "empty", "unsupported"}


class ScreenshotDuplicates(ValidationError):
    def __init__(self, duplicates):
        self.duplicates = duplicates
        super().__init__(
            "Review the matching originals and select the same files to continue."
        )


def start_import(actor, case_id, files, app, submission_id, *, decisions=None):
    get_case(actor, case_id, edit=True)
    count = screenshot_limit()
    if app not in dict(SCREENSHOT_APPS):
        raise ValidationError("Choose a supported messaging app.")
    if not 1 <= len(files) <= count:
        raise ValidationError(f"Choose between 1 and {count} screenshots.")
    limit = screenshot_file_limit()
    if (
        any(
            not isinstance(file, UploadedFile) or not 0 < file.size <= limit
            for file in files
        )
        or sum(file.size for file in files) > screenshot_batch_limit()
    ):
        raise ValidationError("The selected screenshots exceed the upload limits.")
    try:
        submission_id = UUID(str(submission_id))
    except ValueError, TypeError:
        raise ValidationError("Start a new screenshot import.") from None

    with ExitStack() as stack:
        uploads = {}
        total = 0
        for file in files:
            checksum, length = stack.enter_context(
                staged_file_upload(file, limit=limit)
            )
            total += length
            if not 0 < length <= limit or total > screenshot_batch_limit():
                raise ValidationError(
                    "The selected screenshots exceed the upload limits."
                )
            if checksum in uploads:
                raise ValidationError(
                    "Choose each screenshot only once in this import."
                )
            uploads[checksum] = file

        originals = stack.enter_context(retain_uploaded_originals())
        case = get_case(actor, case_id, edit=True, lock=True)
        existing = AnalysisRun.objects.filter(
            case=case,
            requested_by=actor,
            submission_id=submission_id,
            operation=OPERATION,
        ).first()
        if existing:
            if existing.parameters.get("app") != app or list(uploads) != [
                snapshot["sha256"] for snapshot in existing.inputs
            ]:
                raise ValidationError(
                    "This submission was used for different screenshots."
                )
            return existing

        parameters = {"app": app}
        execution = snapshot_execution(OPERATION, parameters, case=case)
        grant = case_grant_revision(case, OPERATION, execution)
        if not grant:
            raise AnalysisError(
                "gateway_not_configured"
                if external_services_allowed(case)
                else "external_processing_disabled"
            )
        decisions = decisions or {}
        reused = {}
        matching = []
        unresolved = False
        for checksum, file in uploads.items():
            choice, confirmation = decisions.get(checksum, ("", ""))
            review = duplicate_review(actor, case, "image", checksum)
            if review:
                matching.append(
                    {
                        "name": file.name,
                        "checksum": checksum,
                        "review": review,
                        "choice": choice,
                    }
                )
                if any(
                    match["kind"] == "image" and str(match["id"]) == choice
                    for match in review.matches
                ):
                    reused[checksum] = choice
                    continue
                if choice != "add" or duplicate_review(
                    actor, case, "image", checksum, confirmation
                ):
                    unresolved = True
            elif choice and choice != "add":
                raise ValidationError("The selected original is no longer available.")
        if unresolved:
            raise ScreenshotDuplicates(matching)

        selections = []
        added = []
        for index, (checksum, file) in enumerate(uploads.items()):
            if checksum in reused:
                selections.append({"kind": "image", "id": reused[checksum]})
                continue
            image = ImageEvidence(
                case=case,
                uploaded_by=actor,
                title=(file.name or "Chat screenshot")[:255],
                file=file,
                submission_id=uuid5(submission_id, f"screenshot:{index}"),
            )
            image.full_clean()
            image.save()
            originals.append(image.file)
            selection = {"kind": "image", "id": str(image.pk)}
            selections.append(selection)
            added.append(selection)
        run, _ = start_run(
            actor,
            case.pk,
            OPERATION,
            selections,
            parameters=parameters,
            submission_id=submission_id,
            approved_execution=execution,
            external_grant_revision=grant,
        )
        if added:
            start_run(
                actor,
                case.pk,
                "image_metadata",
                added,
                submission_id=uuid5(submission_id, "screenshot-image-metadata"),
            )
        return run


def _run(case, run_id, *, lock=False):
    runs = AnalysisRun.objects.filter(case=case, operation=OPERATION)
    if lock:
        runs = runs.select_for_update()
    return get_object_or_404(runs, pk=run_id)


def screenshot_publications(case_id, image_ids):
    """Find owning reviews and a saved message for exact retained screenshots."""
    ids = {str(value) for value in image_ids}
    # A retained source can outlive its review, e.g. when one image from a
    # matched pair is deleted. Its provenance still reserves the surviving image.
    links = (
        ScreenshotMessageSource.objects.filter(
            case_id=case_id,
            image__case_id=case_id,
            image_id__in=ids,
            source_sha256=F("image__sha256"),
            message__case_id=case_id,
            message__screenshot_context__case_id=case_id,
        )
        .order_by("image_id", "message__created_at", "pk")
        .distinct("image_id")
        .values_list("image_id", "message__screenshot_context__import_id", "message_id")
    )
    owners = {}
    for image_id, run_id, message_id in links:
        owners[str(image_id)] = (run_id, message_id)
    # If an investigator explicitly deleted a derived message, the original
    # preparation still owns its held rows. Respect its publication receipt.
    missing = ids - owners.keys()
    if missing:
        input_filter = Q()
        for image_id in missing:
            input_filter |= Q(
                run__inputs__contains=[{"kind": "image", "evidence_id": image_id}]
            )
        published = (
            ScreenshotImportReview.objects.filter(
                input_filter,
                run__case_id=case_id,
                run__operation=OPERATION,
                state__has_key="published",
            )
            .order_by("run__created_at", "pk")
            .values_list("run_id", "state__published")
        )
        for run_id, decisions in published:
            for key in decisions:
                image_id = key.partition(":")[0]
                if image_id in missing:
                    owners.setdefault(image_id, (run_id, None))
    return owners


def published_screenshot_images(run):
    publications = screenshot_publications(
        run.case_id, (entry["evidence_id"] for entry in run.inputs)
    )
    return {image_id: run_id for image_id, (run_id, _) in publications.items()}


def published_screenshot_review(run):
    owners = published_screenshot_images(run)
    if not run.inputs or len(owners) != len(run.inputs):
        return None
    run_ids = set(owners.values())
    if len(run_ids) == 1:
        return (
            AnalysisRun.objects.filter(
                pk=run_ids.pop(),
                case_id=run.case_id,
                operation=OPERATION,
                screenshot_review__isnull=False,
            ).first()
            or run
        )
    return run


def pending_screenshot_reviews(case):
    """Select runs with a visible candidate still awaiting a review decision."""
    return RawSQL(
        """
        SELECT run.id
        FROM core_analysisrun AS run
        JOIN core_analysisresult AS result
          ON result.run_id = run.id AND result.case_id = run.case_id
        LEFT JOIN phone_screenshotimportreview AS review ON review.run_id = run.id
        WHERE run.case_id = %s AND run.operation = %s
          AND run.status IN ('complete', 'partial')
          AND EXISTS (
            SELECT 1
            FROM jsonb_array_elements(result.data -> 'screenshots') AS shot
            JOIN image_imageevidence AS image
              ON image.id = (shot ->> 'evidence_id')::uuid
              AND image.case_id = run.case_id
            CROSS JOIN LATERAL jsonb_array_elements(shot -> 'messages') AS message
            CROSS JOIN LATERAL (
              VALUES (image.id::text || ':' || (message ->> 'ordinal'))
            ) AS candidate(key)
            WHERE NOT image.is_archived AND image.sha256 = shot ->> 'sha256'
              AND review.state -> 'published' -> candidate.key IS NULL
              AND review.state -> 'rows' -> candidate.key ->> 'excluded'
                  IS DISTINCT FROM 'true'
              AND NOT EXISTS (
                SELECT 1
                FROM phone_screenshotmessagesource AS source
                JOIN phone_screenshotmessagecontext AS context
                  ON context.message_id = source.message_id
                JOIN phone_textmessageevidence AS retained
                  ON retained.id = source.message_id
                WHERE source.image_id = image.id AND source.case_id = run.case_id
                  AND source.source_sha256 = image.sha256
                  AND context.case_id = run.case_id
                  AND retained.case_id = run.case_id
                  AND (
                    context.import_id <> run.id
                    OR NOT EXISTS (
                      SELECT 1
                      FROM jsonb_object_keys(review.state -> 'published') AS owned(key)
                      WHERE starts_with(owned.key, image.id::text || ':')
                    )
                  )
              )
              AND NOT EXISTS (
                SELECT 1
                FROM core_analysisrun AS prior
                JOIN phone_screenshotimportreview AS saved ON saved.run_id = prior.id
                CROSS JOIN LATERAL jsonb_object_keys(saved.state -> 'published')
                  AS receipt(key)
                WHERE prior.case_id = run.case_id AND prior.operation = run.operation
                  AND prior.id <> run.id
                  AND prior.inputs @> jsonb_build_array(
                    jsonb_build_object('kind', 'image', 'evidence_id', image.id::text)
                  )
                  AND starts_with(receipt.key, image.id::text || ':')
              )
          )
        """,
        (case.pk, OPERATION),
        output_field=UUIDField(),
    )


def _images(run, state):
    snapshots = {value["evidence_id"]: value for value in run.inputs}
    publications = screenshot_publications(run.case_id, snapshots)
    other_reviews = set(
        ScreenshotImportReview.objects.filter(
            run_id__in={owner for owner, _ in publications.values()} - {run.pk},
            run__case_id=run.case_id,
            run__operation=OPERATION,
        ).values_list("run_id", flat=True)
    )
    retained = {
        str(image.pk): image
        for image in ImageEvidence.objects.filter(case=run.case, pk__in=snapshots)
    }
    result = getattr(run, "result", None)
    if result and result.case_id != run.case_id:
        raise Http404("Screenshot review unavailable.")
    extracted = (
        {entry["evidence_id"]: entry for entry in result.data.get("screenshots", [])}
        if result and run.status in REVIEWABLE
        else {}
    )
    images = []
    recorded_images = {key.partition(":")[0] for key in state.get("published", {})}
    for key in state.get("order") or snapshots:
        snapshot, image = snapshots[key], retained.get(key)
        if image is None or image.sha256 != snapshot["sha256"]:
            raise AnalysisError("source_changed")
        entry = extracted.get(key)
        if entry and (
            entry["sha256"] != image.sha256 or entry["source_id"] != snapshot["id"]
        ):
            raise AnalysisError("source_changed")
        owner_id, saved_message_id = publications.get(key, (None, None))
        # A missing historical draft cannot identify which ordinals were saved.
        owned = owner_id is not None and (
            owner_id != run.pk or key not in recorded_images
        )
        images.append(
            {
                "image": image,
                "status": entry["status"] if entry else "",
                "reason": entry.get("reason", "") if entry else "",
                "messages": [
                    row
                    for row in entry["messages"]
                    if not owned
                    or f"{key}:{row['ordinal']}" in state.get("published", {})
                ]
                if entry
                else [],
                "published_elsewhere": owned,
                "published_review": owner_id if owner_id in other_reviews else None,
                "published_message_id": saved_message_id if owned else None,
            }
        )
    return images


def _saved(run):
    return ScreenshotImportReview.objects.filter(run=run).first()


def get_review(actor, case_id, run_id):
    case = get_case(actor, case_id, edit=True)
    run = _run(case, run_id)
    draft = _saved(run)
    state, revision = (draft.state, draft.revision) if draft else ({}, 0)
    return project(case, run, _images(run, state), state, revision)


def _changeable_review(case, run_id):
    run = _run(case, run_id, lock=True)
    if run.status not in REVIEWABLE:
        raise ValidationError("Wait for screenshot preparation to finish.")
    draft, _ = ScreenshotImportReview.objects.get_or_create(run=run)
    return run, draft


def _check_revision(draft, revision):
    if revision != draft.revision:
        raise ValidationError(
            "This review has changed. Reopen it and review the latest decisions."
        )


def _update_draft(draft, state):
    draft.state = state
    draft.revision += 1
    draft.save(update_fields=["state", "revision", "updated_at"])


@transaction.atomic
def save_review(
    actor,
    case_id,
    run_id,
    revision,
    *,
    people=None,
    order=None,
    rows=None,
    matches=None,
):
    case = get_case(actor, case_id, edit=True, lock=True)
    run, draft = _changeable_review(case, run_id)
    _check_revision(draft, revision)
    state = draft.state.copy()
    published = state.get("published", {})
    if people is not None:
        if published and people != state.get("people"):
            raise ValidationError(
                "The people are fixed once messages have been published."
            )
        if set(people) != set(SIDES):
            raise ValidationError("Choose a person for each side of the chat.")
        state["people"] = {side: chosen_person(case, people[side]) for side in SIDES}
        left, right = (state["people"][side] for side in SIDES)
        if left and left == right:
            raise ValidationError("Choose two different people for this direct chat.")
    if order is not None:
        input_keys = {snapshot["evidence_id"] for snapshot in run.inputs}
        if len(order) != len(input_keys) or set(order) != input_keys:
            raise ValidationError("Order every screenshot in this import once.")
        if order != state.get("order"):
            if published:
                raise ValidationError(
                    "Screenshot order is fixed once messages have been published."
                )
            state["matches"] = {}
        state["order"] = order

    images = _images(run, state)
    if rows or matches:
        candidates = {row["id"]: row for row in candidate_rows(images, state)}
    if rows:
        state["rows"] = state.get("rows", {}).copy()
        for key, values in rows.items():
            if key not in candidates or key in published:
                raise ValidationError("Choose a message that is still in review.")
            row = candidates[key]
            edited = edit_row(case, actor, row, state["rows"].get(key, {}), values)
            state["rows"][key] = edited
            row["excluded"] = edited.get("excluded", False)
    if matches or (rows and state.get("matches")):
        # Editing an excluded row can reactivate its earlier matches. Check the
        # accepted pairs against the edited rows before saving.
        state["matches"] = state.get("matches", {}).copy()
        for key, decision in (matches or {}).items():
            if (
                not state.get("order")
                or decision not in ("match", "separate", "")
                or not overlap_pair(candidates, state["order"], key)
            ):
                raise ValidationError(
                    "Choose two messages still in review from adjacent screenshots."
                )
            if decision:
                state["matches"][key] = decision
            else:
                state["matches"].pop(key, None)
        pairs = (
            pair
            for key, decision in state["matches"].items()
            if decision == "match"
            and (pair := overlap_pair(candidates, state["order"], key))
        )
        matched_groups(candidates.values(), pairs)
    if decisions := state.get("group_matches"):
        updated = project(case, run, images, state, revision)
        versions = {
            row["id"]: row["group_candidate"]["version"]
            for row in updated["rows"]
            if row.get("group_candidate")
        }
        state["group_matches"] = {
            key: decision
            | {
                "invalid": decision.get("invalid", False)
                or decision["candidate"] != versions.get(key)
            }
            for key, decision in decisions.items()
        }
    _update_draft(draft, state)
    return draft.revision


@transaction.atomic
def save_group_match(
    actor, case_id, run_id, revision, row_id, *, target_id=None, proof=""
):
    """Save or clear an explicit comparison of a candidate and retained entry."""
    case = get_case(actor, case_id, edit=True, lock=True)
    run, draft = _changeable_review(case, run_id)
    _check_revision(draft, revision)
    state = draft.state.copy()
    review = project(case, run, _images(run, state), state, revision)
    candidate = next(
        (row.get("group_candidate") for row in review["rows"] if row["id"] == row_id),
        None,
    )
    if candidate is None:
        raise ValidationError("Resolve the screenshot message before comparing it.")
    decisions = state.get("group_matches", {}).copy()
    for key in candidate["rows"]:
        decisions.pop(key, None)
    if target_id is not None:
        target = resolve_message_match(
            case, candidate["sender"], candidate["recipient"], target_id
        )
        if target is None:
            raise ValidationError("Choose an available message in this conversation.")
        require_current_comparison(run, revision, candidate, target, proof)
        target_data = target["data"]
        entry = target_data["group"] or target_data["anchor"]
        candidate_images = {key.partition(":")[0] for key in candidate["rows"]}
        for primary, duplicates, _clock in review["_ready"]:
            if primary["id"] == candidate["primary"]:
                continue
            if match := primary["group_match"]:
                other = match["data"]
                if entry == (other["group"] or other["anchor"]) and any(
                    str(row["image"].pk) in candidate_images
                    for row in (primary, *duplicates)
                ):
                    raise ValidationError(
                        "Match only one message from each screenshot to this entry."
                    )
        decisions[candidate["primary"]] = {
            "candidate": candidate["version"],
            "target": target_data["target"],
            "entry": entry,
            "version": target["version"],
            "actor": str(actor.pk),
            "at": timezone.now().isoformat(),
        }
    state["group_matches"] = decisions
    _update_draft(draft, state)
    return draft.revision


def _message_records(actor, case, run, people, primary, duplicates, clock):
    side = primary["side"]
    opposite = "right" if side == "left" else "left"
    recorded = bool(clock["time_source_id"])
    parsed = (
        date.fromisoformat
        if clock["time_kind"] == "estimated_date"
        else datetime.fromisoformat
    )
    moment = parsed(clock["clock"])
    message = TextMessageEvidence(
        case=case,
        uploaded_by=actor,
        sender_id=people[side],
        recipient_id=people[opposite],
        title="Screenshot message",
        body=primary["text"],
        occurred_at=moment if recorded else None,
    )
    message._prepare_original()
    clock_is_local_image = clock["time_source_kind"] == "image" and clock[
        "time_source_id"
    ] == str(clock["image"].pk)
    context = ScreenshotMessageContext(
        case=case,
        message=message,
        app=run.parameters["app"],
        import_id=run.pk,
        method_version=run.method_version,
        model=run.parameters.get("_execution", {}).get("model", ""),
        position=primary["position"],
        estimated_date=moment if clock["time_kind"] == "estimated_date" else None,
        estimated_at=moment if clock["time_kind"] == "estimated_at" else None,
        time_zone=clock["time_zone"],
        time_label=clock["time_label"] if clock_is_local_image else "",
        time_region=clock.get("time_region") if clock_is_local_image else None,
        time_source_kind=clock["time_source_kind"],
        time_source_id=clock["time_source_id"] or None,
        time_source_sha256=clock["time_source_sha256"],
        time_set_by_id=clock["time_set_by"],
        time_set_at=clock["time_set_at"],
    )
    context.validate_provenance()
    links = []
    for row in (primary, *duplicates):
        link = ScreenshotMessageSource(
            case=case,
            message=message,
            image=row["image"],
            source_sha256=row["image"].sha256,
            position=row["position"],
            region=row["region"],
            raw_text=row["raw_text"],
            side=row["raw_side"],
            partial=row["partial"],
        )
        link.validate_provenance()
        links.append(link)
    return message, context, links


def _publication_id(run, revision):
    return uuid5(run.pk, f"screenshot-publication:{revision}")


def _published_revision(draft, run, actor, revision):
    # The automatic-check batch is committed with its messages, and records
    # every successful approval even after later revisions are published.
    return (
        draft
        and revision < draft.revision
        and CaseAnalysisBatch.objects.filter(
            case_id=run.case_id,
            requested_by=actor,
            submission_id=_publication_id(run, revision),
            scope__type="messages",
            scope__id=str(run.pk),
        ).exists()
    )


def _queue_checks(actor, case, run, revision, published):
    from phone.daily_tasks import wake_case_daily_analysis
    from phone.message_lead_jobs import wake_message_lead_scan

    wake_case_daily_analysis(case.pk)
    first = min(published, key=lambda message: (message.created_at, message.pk))
    wake_message_lead_scan(case.pk, added_message=first.pk)
    start_case_analysis(
        actor,
        case.pk,
        submission_id=_publication_id(run, revision),
        automatic=True,
        scope={
            "type": "messages",
            "id": str(run.pk),
            "message_ids": [str(message.pk) for message in published],
            "source_count": len(published),
            "automatic": True,
        }
        | analysis_scope(case, ["text-message"]),
    )


def _approval_files(case, review):
    files, clocks = {}, {}
    for primary, duplicates, clock in review["_ready"]:
        for row in (primary, *duplicates):
            image = row["image"]
            files["image", str(image.pk)] = (image, screenshot_file_limit())
        if clock["time_source_kind"] in FILE_KINDS:
            key = clock["time_source_kind"], clock["time_source_id"]
            clocks[key] = clock["time_source_sha256"]
    for kind in FILE_KINDS:
        ids = [
            key
            for source_kind, key in clocks.keys() - files.keys()
            if source_kind == kind
        ]
        if ids:
            files.update(
                ((kind, str(item.pk)), (item, None))
                for item in scoped_evidence(case, kind).filter(
                    pk__in=ids, is_archived=False
                )
            )
    if any(
        key not in files or files[key][0].sha256 != checksum
        for key, checksum in clocks.items()
    ):
        raise AnalysisError("source_changed")
    clock_bytes = sum(item.byte_size for item, limit in files.values() if limit is None)
    if clock_bytes > settings.PANDECT_MAX_FILE_BYTES:
        raise ValidationError(
            "The files cited for sent times are too large to verify together. "
            "Clear some sent times, approve the remaining messages, then review "
            "the other times."
        )
    return files


def _file_version(source):
    item = source.item
    return (item.file.name, item.sha256, item.byte_size, storage_identity(source))


def _verify_approval_file(source, limit):
    if limit is None:
        verify_file_contents(source.item, source.item.case_id)
    else:
        read_source(source, maximum=limit)


def publish_ready(actor, case_id, run_id, revision, *, review=None, approved=None):
    case = get_case(actor, case_id, edit=True)
    run = _run(case, run_id)
    draft = _saved(run)
    if _published_revision(draft, run, actor, revision):
        return draft.revision
    if review is None:
        state = draft.state if draft else {}
        review = project(
            case, run, _images(run, state), state, draft.revision if draft else 0
        )
    elif review["run"].pk != run.pk or review["run"].case_id != case.pk:
        raise ValidationError("Choose the current screenshot review.")
    if review["revision"] != revision:
        raise ValidationError(
            "This review has changed. Reopen it and review the latest decisions."
        )
    groups = [primary["approval"] for primary, _, _ in review["_ready"]]
    if approved is not None and approved != groups:
        raise ValidationError(
            "The ready messages have changed. Reopen the review before approval."
        )
    # Read the large originals before serializing case writes. Validate the same
    # local file identity under the lock. Other storage uses a locked digest.
    staged = {}
    for key, (item, limit) in _approval_files(case, review).items():
        kind, identifier = key
        source = Source(identifier, kind, item)
        version = _file_version(source)
        if version[-1] is not None:
            _verify_approval_file(source, limit)
            if _file_version(source) != version:
                raise AnalysisError("source_changed")
        staged[key] = version
    return _publish_staged(actor, case_id, run_id, revision, groups, staged)


@transaction.atomic
def _publish_staged(actor, case_id, run_id, revision, groups, staged):
    case = get_case(actor, case_id, edit=True, lock=True)
    run, draft = _changeable_review(case, run_id)
    state = draft.state.copy()
    if _published_revision(draft, run, actor, revision):
        return draft.revision
    _check_revision(draft, revision)
    images = _images(run, state)
    review = project(case, run, images, state, draft.revision)
    current = [primary["approval"] for primary, _, _ in review["_ready"]]
    if current != groups:
        raise ValidationError(
            "The ready messages have changed. Reopen the review before approval."
        )
    if not current:
        raise ValidationError("This review has no ready messages to publish.")
    files = _approval_files(case, review)
    if files.keys() != staged.keys():
        raise AnalysisError("source_changed")
    for key, (item, limit) in files.items():
        kind, identifier = key
        source = Source(identifier, kind, item)
        version = _file_version(source)
        if version != staged[key]:
            raise AnalysisError("source_changed")
        if version[-1] is None:
            _verify_approval_file(source, limit)
    state["published"] = state.get("published", {}).copy()
    state["rows"] = state.get("rows", {}).copy()
    if "group_matches" in state:
        state["group_matches"] = state["group_matches"].copy()
    published, contexts, links, matches = [], [], [], []
    for primary, duplicates, clock in review["_ready"]:
        message, context, regions = _message_records(
            actor, case, run, review["people"], primary, duplicates, clock
        )
        published.append(message)
        if decision := primary.get("group_match"):
            matches.append((message, decision))
        contexts.append(context)
        links.extend(regions)
        for row in (primary, *duplicates):
            state["published"][row["id"]] = [
                "published" if row is primary else "matched",
                str(message.pk),
            ]
            state["rows"].pop(row["id"], None)
            if "group_matches" in state:
                state["group_matches"].pop(row["id"], None)
    TextMessageEvidence.objects.bulk_create(published)
    ScreenshotMessageContext.objects.bulk_create(contexts)
    ScreenshotMessageSource.objects.bulk_create(links)
    for message, decision in matches:
        attach_message_match(case, message, decision)
    add_sources(case.pk, "message", [message.pk for message in published])
    _update_draft(draft, state)
    _queue_checks(actor, case, run, revision, published)
    return draft.revision
