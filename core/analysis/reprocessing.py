"""Prepare bounded ingest and reprocessing runs with retained execution routes."""

import json
from datetime import timedelta
from functools import partial
from uuid import uuid5

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404

from cases.permissions import get_case, require_verified_email
from core.analysis.approval import require_transfer_review, transfer_confirmation
from core.analysis.errors import AnalysisError, error_message
from core.analysis.execution import (
    GEOGRAPHIC,
    available_executions,
    batch_grant_revision,
    case_grant_revision,
    requires_inference,
    selected_ai_executions,
    snapshot_execution,
)
from core.analysis.history import (
    communication_selection,
    comparison_parameters,
    location_selection,
    wording_search_revision,
    wording_selection,
)
from core.analysis.operations import OPERATIONS
from core.analysis.services import start_run
from core.analysis.source_limits import check_material_size
from core.analysis.source_resolution import SourceResolutionCache, resolve_snapshots
from core.analysis.source_selection import snapshot_source_references
from core.analysis.sources import source_id
from core.evidence.queries import get_evidence, scoped_evidence
from core.evidence.types import CALL_KINDS, COMMUNICATION_KINDS, KINDS, LOCATION_KINDS
from core.models import AnalysisRun, CaseAnalysisBatch
from core.storage import private_file
from phone.models import CallEvidenceAttachment
from text.analysis import passages

MODEL_PARAMETERS = {
    "transcription": {},
    "ocr": {},
    "plate_ocr": {},
    "narrative_relationships": {},
    "text_topics": {OPERATIONS["text_topics"].optional_inference[0]: True},
    "content_events": {},
    "session_summaries": {"gap_minutes": 60},
    "conversation_link": {
        OPERATIONS["conversation_link"].optional_inference[0]: True,
        "time_window_minutes": 10,
    },
}
MODE_LABELS = {
    "local": "Local checks and private services",
    "external": "External services",
    "both": "Local, private and external services",
}
ANALYSIS_VERSION = 2


def reprocessing_executions():
    """Return reviewable routes, never credentials or a connectivity probe."""
    routes = {
        f"{operation}:gateway": snapshot_execution(
            operation, parameters | {"backend": "gateway"}
        )
        for operation, parameters in MODEL_PARAMETERS.items()
    }
    for operation in ("geocode_locations", "geographic_context"):
        routes[operation] = snapshot_execution(operation, {})
    return routes


def analysis_scope(case, kinds):
    """Freeze the case's model routes, geographic services and search destination."""
    kinds = set(kinds)
    audio_routes = (
        selected_ai_executions(case, "transcription", {})
        if kinds.intersection((*CALL_KINDS, "audio"))
        else {}
    )
    operations = []
    if kinds - {"audio", *LOCATION_KINDS} or audio_routes:
        operations.extend(("text_topics", "content_events", "narrative_relationships"))
    if kinds.intersection({"image", "document"}):
        operations.append("ocr")
    if "image" in kinds:
        operations.append("plate_ocr")
    if "text-message" in kinds:
        operations.append("session_summaries")
    if kinds.intersection(COMMUNICATION_KINDS):
        operations.append("conversation_link")
    if kinds.intersection(LOCATION_KINDS):
        operations.extend(GEOGRAPHIC)
    executions = {
        f"transcription:{backend}": route for backend, route in audio_routes.items()
    }
    for operation in operations:
        if operation in GEOGRAPHIC:
            for route in available_executions(case, operation, {}).values():
                executions[operation] = route
        else:
            for backend, route in selected_ai_executions(
                case, operation, MODEL_PARAMETERS[operation]
            ).items():
                executions[f"{operation}:{backend}"] = route
    return {
        "analysis_version": ANALYSIS_VERSION,
        "search_revision": wording_search_revision(case),
        "executions": executions,
        "external_grants": {
            key.partition(":")[0]: case_grant_revision(
                case, key.partition(":")[0], route
            )
            for key, route in executions.items()
            if route and route["location"] == "external"
        },
    }


def reprocessing_confirmation(case, actor, kinds, scope, *, evidence_id=None):
    routes = scope["executions"]
    return transfer_confirmation(
        case,
        actor,
        ["reprocess", sorted(kinds), str(evidence_id), list(routes)],
        routes.values(),
        indexing=scope["search_revision"],
    )


def validate_reprocessing_executions(batch):
    current = reprocessing_executions()
    if any(
        current.get(key) != value for key, value in batch.scope["executions"].items()
    ):
        raise AnalysisError("execution_changed")


@transaction.atomic
def start_reprocessing(
    actor, case_id, *, submission_id, kinds, reviewed_kinds=(), route_token=""
):
    case = get_case(actor, case_id, edit=True, lock=True)
    if not isinstance(kinds, (list, tuple)) or not kinds or set(kinds) - KINDS.keys():
        raise ValidationError("Choose at least one supported evidence type.")
    kinds = sorted(set(kinds))
    existing = CaseAnalysisBatch.objects.filter(
        case=case, requested_by=actor, submission_id=submission_id
    ).first()
    if existing:
        if (
            existing.scope.get("type") != "reprocess"
            or existing.scope.get("kinds") != kinds
        ):
            raise ValidationError(
                "This submission was already used for another analysis."
            )
        return existing, False
    scope = {"type": "reprocess", "kinds": kinds} | analysis_scope(case, kinds)
    # One notice covers every checkbox, including those the investigator cleared.
    shown = sorted(set(reviewed_kinds).union(kinds))
    review_scope = scope if shown == kinds else analysis_scope(case, shown)
    require_transfer_review(
        route_token, reprocessing_confirmation(case, actor, shown, review_scope)
    )
    if (
        CaseAnalysisBatch.objects.filter(
            case=case,
            scope__type="reprocess",
            scope__kinds=kinds,
            scope__analysis_version=scope["analysis_version"],
            scope__executions=scope["executions"],
            scope__external_grants=scope["external_grants"],
        )
        .filter(
            Q(status=CaseAnalysisBatch.Status.QUEUED)
            | Q(
                runs__case=case,
                runs__status__in=(
                    AnalysisRun.Status.QUEUED,
                    AnalysisRun.Status.RUNNING,
                ),
            )
        )
        .exists()
    ):
        raise ValidationError(
            "Reprocessing for these evidence types is already in progress. "
            "Follow its progress in Processing."
        )
    from core.analysis.bulk import start_case_analysis

    return start_case_analysis(actor, case.pk, submission_id=submission_id, scope=scope)


def _originals(batch, case, kind):
    return scoped_evidence(case, kind).filter(
        is_archived=False, created_at__lte=batch.created_at
    )


def _source_time_field(kind, additions):
    if additions:
        return "created_at"
    if kind in COMMUNICATION_KINDS:
        return "occurred_at"
    if kind in LOCATION_KINDS:
        return "observed_at"
    return "created_at"


def _next_page(batch, case):
    from core.analysis.bulk import retained_cursor_time

    call_history = batch.scope["type"] == "call-history"
    phases = [
        phase
        for kind in batch.scope["kinds"]
        for phase in (
            (kind, f"{kind}:additions")
            if kind in CALL_KINDS and not call_history
            else (kind,)
        )
    ]
    for phase in phases:
        if batch.source_kind and phases.index(phase) < phases.index(batch.source_kind):
            continue
        kind, _, additions = phase.partition(":")
        originals = _originals(batch, case, kind)
        if "image_ids" in batch.scope:
            originals = originals.filter(pk__in=batch.scope["image_ids"])
        if call_history:
            originals = originals.filter(
                import_row__batch_id=batch.scope["id"],
                sender_id__isnull=False,
                recipient_id__isnull=False,
            )
        if additions:
            parent = "phone_call" if kind == "phone-call" else "facetime"
            queryset = CallEvidenceAttachment.objects.filter(
                case=case,
                created_at__lte=batch.created_at,
                **{f"{parent}__in": originals.values("pk")},
            )
        else:
            queryset = originals
        time_field = _source_time_field(kind, additions)
        if phase == batch.source_kind and batch.source_cursor:
            if batch.source_checkpoint is not None:
                moment = retained_cursor_time(batch)
            else:
                model = CallEvidenceAttachment if additions else KINDS[kind]
                previous = (
                    model.objects.filter(case=case, pk=batch.source_cursor)
                    .only(time_field)
                    .first()
                )
                if previous is None:
                    raise AnalysisError("source_unavailable")
                moment = getattr(previous, time_field)
            if moment is None:
                queryset = queryset.filter(
                    **{f"{time_field}__isnull": True, "pk__gt": batch.source_cursor}
                )
            else:
                queryset = queryset.filter(
                    Q(**{f"{time_field}__gt": moment})
                    | Q(**{time_field: moment, "pk__gt": batch.source_cursor})
                    | Q(**{f"{time_field}__isnull": True})
                )
        limit = min(25, settings.PANDECT_ANALYSIS_MAX_SOURCES)
        fields = ("pk", time_field, parent) if additions else ("pk", time_field)
        rows = list(
            queryset.only(*fields).order_by(F(time_field).asc(nulls_last=True), "pk")[
                :limit
            ]
        )
        if rows:
            batch.source_kind = phase
            return kind, bool(additions), rows
    return "", False, []


def _error(batch, kind, evidence_id, code, *, operation=""):
    # Reprocessing counts failed preparation attempts, independently of its
    # bounded error sample. Legacy local batches keep counting unavailable sources.
    batch.unavailable_sources += 1
    if len(batch.preparation_errors) < 100:
        batch.preparation_errors.append(
            {
                "kind": kind,
                "evidence_id": str(evidence_id),
                "operation": operation,
                "message": error_message(code),
            }
        )


def _preparation_error_code(error):
    if isinstance(error, AnalysisError) or (
        isinstance(error, ValidationError)
        and getattr(error, "code", "") == "source_material_limit"
    ):
        return error.code
    return "source_unavailable"


def _followup_allowed(batch, previous_run, operation):
    # A separate request reusing the extraction has its own reviewed scope.
    if not previous_run or previous_run.batch_id != batch.pk:
        return True
    reviewed = previous_run.parameters.get("_retry_followups")
    return reviewed is None or operation in reviewed


def _queue(
    batch,
    operation,
    choices,
    parameters=None,
    *,
    marker="",
    previous_run=None,
    source_cache=None,
):
    if not choices:
        return
    if OPERATIONS[operation].context_required:
        raise ValidationError("This analysis requires an explicit context selection.")
    parameters = parameters or {}
    purpose = requires_inference(operation, parameters)
    key = (
        f"{operation}:{parameters.get('backend', 'gateway')}" if purpose else operation
    )
    route = batch.scope["executions"].get(key)
    if (purpose or operation in GEOGRAPHIC) and not route:
        return
    if purpose and not _followup_allowed(batch, previous_run, operation):
        _error(
            batch,
            choices[0]["kind"],
            choices[0]["id"],
            "retry_approval_required",
            operation=operation,
        )
        return
    versioned = batch.scope.get("analysis_version") == ANALYSIS_VERSION
    parameters = parameters | {
        "_reprocessing": {
            "batch_id": str(batch.pk),
            "selected_sources": len(choices),
            "bounded_comparison": True,
        }
    }
    identity = (
        json.dumps([operation, choices, parameters], sort_keys=True)
        if versioned
        else f"{batch.source_kind}:{operation}:{choices[0]}:{marker}:"
        f"{parameters.get('backend', '')}:{parameters.get('reverse', '')}"
    )
    submission_id = uuid5(batch.pk, identity)
    try:
        _, created = start_run(
            batch.requested_by,
            batch.case_id,
            operation,
            choices,
            parameters=parameters,
            submission_id=submission_id,
            batch=batch,
            previous_run=previous_run,
            prepared=True,
            source_cache=source_cache,
            approved_execution=route,
            external_grant_revision=batch_grant_revision(batch.scope, operation),
        )
    except (AnalysisError, ValidationError, Http404) as error:
        _error(
            batch,
            choices[0]["kind"],
            choices[0]["id"],
            _preparation_error_code(error),
            operation=operation,
        )
    else:
        batch.queued_runs += created


def _model_checks(
    batch,
    operation,
    choices,
    parameters=None,
    *,
    marker="",
    previous_run=None,
    source_cache=None,
):
    parameters = parameters or {}
    if (
        batch.scope.get("analysis_version") == ANALYSIS_VERSION
        and OPERATIONS[operation].optional_inference
    ):
        parameters = parameters | {"_suggestions_only": True}
    _queue(
        batch,
        operation,
        choices,
        parameters | {"backend": "gateway"},
        marker=marker,
        previous_run=previous_run,
        source_cache=source_cache,
    )


def _has_model_route(batch, operation):
    return f"{operation}:gateway" in batch.scope["executions"]


def _groups(entries, *, count, characters):
    group, size = [], 0
    for choice, length in entries:
        if group and (len(group) >= count or size + length > characters):
            yield group
            group, size = [], 0
        group.append(choice)
        size += length
    if group:
        yield group


def _text_checks(
    batch,
    entries,
    *,
    writing=False,
    direct_message_ids=(),
    communications=False,
    marker="",
    previous_run=None,
    history=None,
    source_cache=None,
):
    queue = partial(
        _queue,
        batch,
        marker=marker,
        previous_run=previous_run,
        source_cache=source_cache,
    )
    models = partial(
        _model_checks,
        batch,
        marker=marker,
        previous_run=previous_run,
        source_cache=source_cache,
    )
    limit = settings.PANDECT_ANALYSIS_MAX_SOURCES
    local_checks = batch.scope.get("mode") != "external"
    for choices in _groups(entries, count=limit, characters=1_000_000):
        if local_checks:
            queue("entities", choices)
            queue(
                "text_topics",
                choices,
                {"include_summary": False},
                marker=f"keywords:{marker}",
            )
            if writing:
                queue("style_profiles", choices)
            direct = [
                choice for choice in choices if choice["id"] in direct_message_ids
            ]
            if direct:
                group, parameters = _history_communication(
                    batch, direct, {"gap_minutes": 60}, history, minutes=60
                )
                if batch.scope.get("analysis_version") != ANALYSIS_VERSION:
                    queue("sessions", group, parameters)
                queue("comm_patterns", group, parameters)
    if local_checks:
        for choices in _groups(
            entries,
            count=min(passages.MAX_SOURCES, limit),
            characters=passages.MAX_CHARACTERS,
        ):
            selection, parameters = choices, {}
            if history and _followup_allowed(batch, previous_run, "wording_search"):
                case, rows = history
                selection = wording_selection(
                    case,
                    batch,
                    choices,
                    [rows[source_id(choice)][1] for choice in choices],
                )
                parameters = comparison_parameters(choices, selection, {})
            if (
                len(selection) > 1
                or batch.scope.get("analysis_version") != ANALYSIS_VERSION
            ):
                queue("copied_text", selection, parameters)
    for choices in _groups(entries, count=min(20, limit), characters=16_000):
        models("text_topics", choices, {"include_summary": True})
        models("content_events", choices)
        models("narrative_relationships", choices)
        direct = [choice for choice in choices if choice["id"] in direct_message_ids]
        if direct and _has_model_route(batch, "session_summaries"):
            group, parameters = _history_communication(
                batch, direct, {"gap_minutes": 60}, history, minutes=60, model=True
            )
            models("session_summaries", group, parameters)
        if communications:
            if local_checks:
                group, parameters = _history_communication(
                    batch, choices, {"time_window_minutes": 10}, history, minutes=10
                )
                queue("conversation_link", group, parameters)
            if _has_model_route(batch, "conversation_link"):
                group, parameters = _history_communication(
                    batch,
                    choices,
                    {"semantic_links": True, "time_window_minutes": 10},
                    history,
                    minutes=10,
                    model=True,
                )
                models("conversation_link", group, parameters)


def _history_communication(
    batch, choices, parameters, history, *, minutes, model=False
):
    if not history:
        return choices, parameters
    case, rows = history
    selected = [rows[source_id(choice)] for choice in choices]
    combined = communication_selection(
        case,
        batch,
        choices,
        [row for row, _ in selected],
        minutes=minutes,
        include_calls=minutes == 10,
        session_replies=minutes == 60,
        count=20 if model else None,
        characters=16_000 if model else 1_000_000,
        anchor_chars=sum(len(body) for _, body in selected),
    )
    return combined, comparison_parameters(choices, combined, parameters)


def _communication_checks(batch, case, kind, rows, choices, source_cache):
    paired = [
        (row, choice)
        for row, choice in zip(rows, choices, strict=True)
        if row.sender_id and row.recipient_id
    ]
    if not paired:
        return
    rows, choices = zip(*paired, strict=True)
    history = None
    if batch.scope["type"] in {"added", "call-history"}:
        history = (
            case,
            {
                source_id(choice): (row, getattr(row, "body", ""))
                for row, choice in zip(rows, choices, strict=True)
            },
        )
    combined = list(choices)
    timed = [row for row in rows if row.occurred_at is not None]
    if timed and batch.scope["type"] != "call-history":
        for other_kind in batch.scope.get("kinds", []):
            if other_kind not in COMMUNICATION_KINDS or other_kind == kind:
                continue
            # Message pages already compare their selected calls. Avoid pulling
            # an unbounded amount of message text into a call-metadata page.
            if other_kind == "text-message":
                continue
            available = _originals(batch, case, other_kind).filter(
                occurred_at__gte=timed[0].occurred_at - timedelta(minutes=10),
                occurred_at__lte=timed[-1].occurred_at + timedelta(minutes=10),
                sender_id__isnull=False,
                recipient_id__isnull=False,
            )
            slots = settings.PANDECT_ANALYSIS_MAX_SOURCES - len(combined)
            combined.extend(
                {"kind": other_kind, "id": str(pk)}
                for pk in available.order_by("occurred_at", "pk").values_list(
                    "pk", flat=True
                )[: max(0, slots)]
            )
    if batch.scope.get("mode") != "external":
        selection, parameters = _history_communication(
            batch, combined, {"time_window_minutes": 10}, history, minutes=10
        )
        _queue(
            batch, "conversation_link", selection, parameters, source_cache=source_cache
        )
    if not _has_model_route(batch, "conversation_link"):
        return
    # Model bounds apply to whole originals; never truncate message bodies.
    for group in _groups(
        [
            (choice, len(getattr(row, "body", "")))
            for row, choice in zip(rows, choices, strict=True)
        ],
        count=min(20, settings.PANDECT_ANALYSIS_MAX_SOURCES),
        characters=16_000,
    ):
        extras = [choice for choice in combined if choice["kind"] != kind]
        # Other message bodies have not been included in this chunk's character bound.
        extras = [choice for choice in extras if choice["kind"] in CALL_KINDS]
        selection = (
            group + extras[: max(0, settings.PANDECT_ANALYSIS_MAX_SOURCES - len(group))]
        )
        selection, parameters = _history_communication(
            batch,
            selection,
            {"semantic_links": True, "time_window_minutes": 10},
            history,
            minutes=10,
            model=True,
        )
        _model_checks(
            batch, "conversation_link", selection, parameters, source_cache=source_cache
        )


def prepare_reprocessing(batch, case):
    """Prepare one bounded group inside the batch cursor's transaction."""
    from core.analysis.bulk import save_source_cursor

    if batch.scope.get("analysis_version") != ANALYSIS_VERSION:
        validate_reprocessing_executions(batch)
    kind, additions, rows = _next_page(batch, case)
    if not rows:
        return False
    processed = _prepare_sources(batch, case, kind, additions, rows)
    batch.processed_sources += processed
    save_source_cursor(batch, rows[processed - 1], _source_time_field(kind, additions))
    return True


def prepare_added_evidence(batch, case):
    if "image_ids" in batch.scope:
        return prepare_reprocessing(batch, case)
    kind = batch.scope["kind"]
    evidence_id = batch.scope["id"]
    attachment_id = batch.scope.get("attachment_id")
    try:
        original = get_evidence(case, kind, evidence_id, identity_only=True)
        if original.is_archived:
            raise AnalysisError("source_archived")
        if attachment_id:
            attachment = (
                original.attachments.filter(case=case, pk=attachment_id)
                .only("pk", "phone_call", "facetime")
                .first()
            )
            if attachment is None:
                raise Http404
    except (AnalysisError, Http404) as error:
        code = error.code if isinstance(error, AnalysisError) else "source_unavailable"
        _error(batch, kind, evidence_id, code)
    else:
        batch.source_kind = kind
        if batch.scope.get("reprocess") and kind in CALL_KINDS:
            if not batch.source_cursor:
                _prepare_sources(batch, case, kind, False, [original])
                batch.processed_sources = 1
            additions = original.attachments.filter(
                case=case, created_at__lte=batch.created_at
            )
            if batch.source_cursor:
                additions = additions.filter(pk__gt=batch.source_cursor)
            rows = list(
                additions.only("pk", "phone_call", "facetime").order_by("pk")[
                    : min(25, settings.PANDECT_ANALYSIS_MAX_SOURCES)
                ]
            )
            if rows:
                processed = _prepare_sources(batch, case, kind, True, rows)
                batch.processed_sources += processed
                batch.source_cursor = rows[processed - 1].pk
            return bool(rows)
        _prepare_sources(
            batch,
            case,
            kind,
            bool(attachment_id),
            [attachment] if attachment_id else [original],
        )
        if attachment_id and batch.scope.get("new_call"):
            _prepare_sources(batch, case, kind, False, [original])
    batch.processed_sources = 1
    batch.source_cursor = attachment_id or evidence_id
    return False


def prepare_vehicle_import(batch, case):
    from core.analysis.bulk import retained_cursor_time, save_source_cursor
    from core.analysis.import_checks import imported_sources

    kind, observations = imported_sources(case, batch.scope)
    observations = observations.filter(is_archived=False)
    if batch.source_cursor:
        vehicle_id = batch.source_checkpoint["vehicle_id"]
        moment = retained_cursor_time(batch)
        if moment is None:
            remaining = Q(observed_at__isnull=True, pk__gt=batch.source_cursor)
        else:
            remaining = (
                Q(observed_at__gt=moment)
                | Q(observed_at=moment, pk__gt=batch.source_cursor)
                | Q(observed_at__isnull=True)
            )
        observations = observations.filter(
            Q(vehicle_id__gt=vehicle_id) | Q(remaining, vehicle_id=vehicle_id)
        )
    limit = min(25, settings.PANDECT_ANALYSIS_MAX_SOURCES)
    rows = list(
        observations.only("pk", "vehicle", "observed_at").order_by(
            "vehicle_id", F("observed_at").asc(nulls_last=True), "pk"
        )[:limit]
    )
    if not rows:
        return False
    batch.source_kind = kind
    processed = _prepare_sources(batch, case, kind, False, rows)
    batch.processed_sources += processed
    last = rows[processed - 1]
    save_source_cursor(batch, last, "observed_at", vehicle_id=str(last.vehicle_id))
    return True


def _prepare_sources(batch, case, kind, additions, rows):
    versioned = batch.scope.get("analysis_version") == ANALYSIS_VERSION
    local_checks = batch.scope.get("mode") != "external"
    valid, choices, entries = [], [], []
    text_rows = {}
    source_cache = SourceResolutionCache(case, active_only=True)
    queue = partial(_queue, batch, source_cache=source_cache)
    models = partial(_model_checks, batch, source_cache=source_cache)
    material = processed = 0
    for row in rows:
        item_id = (
            (row.phone_call_id if kind == "phone-call" else row.facetime_id)
            if additions
            else row.pk
        )
        choice = {"kind": kind, "id": str(item_id)}
        if additions:
            choice["attachment_id"] = str(row.pk)
        try:
            size = check_material_size(case, [choice])
            if material + size > settings.PANDECT_ANALYSIS_MAX_BYTES:
                # This source fits on its own. Resume with it on the next step.
                break
            material += size
            snapshots = snapshot_source_references(case, [choice])
            (source,) = resolve_snapshots(snapshots, case, cache=source_cache)
        except (AnalysisError, ValidationError, Http404) as error:
            _error(batch, kind, item_id, _preparation_error_code(error))
            processed += 1
            continue
        processed += 1
        item = source.item
        row = source.attachment if additions else item
        valid.append(row)
        choices.append(choice)
        text = source.text
        if text.strip():
            entries.append((choice, len(text)))
            text_rows[source_id(choice)] = (item, text)
        if kind == "document":
            operation = "native_text"
            header = b""
            if versioned and row.file:
                try:
                    with private_file(row, case.pk).open("rb") as original:
                        header = original.read(8)
                    if header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
                        operation = "ocr"
                except OSError:
                    _error(
                        batch, kind, row.pk, "source_unavailable", operation=operation
                    )
                    continue
            queue(operation, [choice], {"automatic_followup": True})
            if versioned and operation == "native_text" and header.startswith(b"%PDF-"):
                models("ocr", [choice], {"automatic_followup": True})
        elif kind == "image":
            if local_checks:
                queue("image_metadata", [choice])
            models("plate_ocr", [choice])
            models("ocr", [choice], {"automatic_followup": True})
        elif kind == "audio" or (additions and row.file):
            if local_checks:
                queue("audio_metadata", [choice])
            parameters = {"automatic_followup": True}
            if versioned:
                identity = f"transcript:{kind}:{item.pk}:{row.pk if additions else ''}"
                parameters["_transcript_group"] = str(uuid5(batch.pk, identity))
            models(
                "transcription",
                [choice],
                parameters,
            )
    if valid and versioned and local_checks and kind == "text-message":
        from phone.grouping_jobs import register_message_pairs

        register_message_pairs(batch, case, valid)
    if entries:
        _text_checks(
            batch,
            entries,
            writing=kind in {"text", "text-message"},
            direct_message_ids=(
                {str(row.pk) for row in valid if row.recipient_id is not None}
                if kind == "text-message"
                else ()
            ),
            communications=additions,
            history=(case, text_rows) if batch.scope["type"] == "added" else None,
            source_cache=source_cache,
        )
    if kind in COMMUNICATION_KINDS and not additions:
        _communication_checks(batch, case, kind, valid, choices, source_cache)
    if kind in LOCATION_KINDS:
        if local_checks:
            for operation in (
                "location_quality",
                "normalize_addresses",
                "spatial_groups",
                "candidate_visits",
                "candidate_trips",
                "movement_routines",
                "colocation",
                "travel_discrepancies",
            ):
                selection, parameters = choices, {}
                if batch.scope["type"] in {"added", "vehicle"} and operation not in {
                    "location_quality",
                    "normalize_addresses",
                }:
                    selection = location_selection(
                        case, batch, kind, choices, valid, operation
                    )
                    parameters = comparison_parameters(choices, selection, {})
                queue(operation, selection, parameters)
        addresses = choices
        positions = choices
        if versioned:
            addresses = [
                choice
                for row, choice in zip(valid, choices, strict=True)
                if row.address.strip()
            ]
            positions = [
                choice
                for row, choice in zip(valid, choices, strict=True)
                if row.latitude is not None and row.longitude is not None
            ]
            route = batch.scope["executions"].get("geocode_locations")
            if (
                route
                and route["location"] == "local"
                and batch.scope["type"] != "reprocess"
                and not batch.scope.get("reprocess")
            ):
                from geo.map_geocoding import unused_local_forward_choices

                addresses = unused_local_forward_choices(case, kind, addresses, route)
        queue("geocode_locations", addresses)
        queue("geographic_context", positions)
        queue("geocode_locations", positions, {"reverse": True})
    return processed


def follow_up_reprocessing(run, result, *, batch_id=None):
    """Keep extraction published when a follow-up cannot be prepared."""
    batch_id = batch_id or run.batch_id
    batch = CaseAnalysisBatch.objects.select_related("requested_by").get(
        pk=batch_id, case_id=run.case_id
    )
    failure = ""
    try:
        case = get_case(batch.requested_by, batch.case_id, edit=True, lock=True)
        require_verified_email(batch.requested_by)
        if batch.scope.get("analysis_version") != ANALYSIS_VERSION:
            validate_reprocessing_executions(batch)
    except (AnalysisError, Http404, PermissionDenied) as error:
        failure = error.code if isinstance(error, AnalysisError) else "access_removed"
    # Preparation locks the case before the batch; use the same order here.
    batch = CaseAnalysisBatch.objects.select_for_update().get(
        pk=batch_id, case_id=run.case_id
    )
    if failure:
        _error(
            batch,
            run.inputs[0]["kind"],
            run.inputs[0]["evidence_id"],
            failure,
        )
    else:
        entries = []
        history = {}
        for source in run.inputs:
            text = "\n".join(
                piece.get("text", "")
                for piece in result.data.get("items", [])
                if source["id"] in piece.get("source_ids", [])
            )
            if text.strip():
                choice = {
                    "kind": source["kind"],
                    "id": source["evidence_id"],
                    "result_id": str(result.pk),
                }
                if source.get("attachment_id"):
                    choice["attachment_id"] = source["attachment_id"]
                entries.append((choice, len(text)))
                if batch.scope["type"] == "added":
                    item = get_evidence(case, source["kind"], source["evidence_id"])
                    history[source_id(choice)] = (item, text)
        if entries and result.data.get("outcome", "complete") in {
            "complete",
            "partial",
        }:
            _text_checks(
                batch,
                entries,
                marker=str(result.pk),
                previous_run=run,
                communications=any(
                    source["kind"] in CALL_KINDS for source in run.inputs
                ),
                history=(case, history) if history else None,
            )
    batch.save(
        update_fields=["queued_runs", "preparation_errors", "unavailable_sources"]
    )


def describe_reprocessing_selection(data, run):
    scope = run.parameters.get("_reprocessing")
    if scope is None:
        return
    data.setdefault("metrics", {})["reprocessing_selection"] = scope
    if "_comparison" not in run.parameters:
        data.setdefault("warnings", []).append(
            "This run covers only its retained selection. Comparisons do not span "
            "separate groups; a group boundary can cut an exchange or journey."
        )
