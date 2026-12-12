"""Exact, case-scoped deletion inventories shared by product and admin."""

import hashlib
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from itertools import batched, chain

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import (
    Exists,
    F,
    Func,
    JSONField,
    OuterRef,
    Q,
    Subquery,
    Value,
)
from django.db.models.deletion import Collector, ProtectedError
from django.db.models.functions import JSONObject, Substr
from django.http import Http404, StreamingHttpResponse
from django.utils import timezone

from cases.deletion import (
    BoundedCaseDelete,
    CaseDeletionBlocked,
    CaseDeletionTooLarge,
    collected_querysets,
    deletion_records,
    outside_case,
)
from cases.permissions import get_case
from core.analysis.operations import OPERATIONS
from core.evidence.queries import same_case_evidence, scoped_evidence
from core.evidence.types import CALL_KINDS, FILE_KINDS, KIND_LABELS, KINDS
from core.models import (
    AnalysisRun,
    ChatSource,
    ChatTurn,
    DeletionReview,
    EvidenceChat,
    ImportantItem,
    ImportantNote,
    SavedSelection,
)
from core.storage import case_storage_key
from core.tasks import expire_deletion_review
from geo.models import (
    VehicleLocationEvidence,
    VehicleLocationImport,
    VehicleLocationImportRow,
    VehicleTrip,
    VehicleTripGeneration,
)
from phone.message_csv import source_row_description
from phone.message_groups import order_message_group_members
from phone.models import (
    CallHistoryImport,
    CallHistoryRow,
    CallPersonLink,
    CommunicationContext,
    ConversationDeletion,
    ConversationGrouping,
    ConversationMessageGroup,
    ConversationMessageMembership,
    ConversationSession,
    ConversationSessionMember,
    DailyConversationReport,
    InstagramReview,
    InstagramSource,
    InstagramThread,
    MessageImageAttachment,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
)
from socialmedia.models import SherlockReview

logger = logging.getLogger("pandect.evidence")

CASE_CONFLICT = (
    "Related material has inconsistent case links. "
    "Ask an operator to correct them before deleting this evidence."
)
CHANGED = (
    "What will be removed has changed. Review the updated inventory and confirm again."
)
DELETION_ROW_LIMIT = 10_000
DELETION_BYTE_LIMIT = 16 * 1024**2
DELETION_TOO_LARGE = (
    "This selection exceeds the safe deletion inventory limit. "
    "Select fewer records, or ask an operator for help with a single record."
)
SALT = "core.evidence.deletion-inventory"
REVIEW_PAGE_SIZE = 50
MODEL_KINDS = {model: kind for kind, model in KINDS.items()}
INVENTORY_LABELS = {
    "analysisfinding": "Searchable finding",
    "analysisfindingsource": "Finding source reference",
    "analysisartifact": "Generated file record",
    "extractedpassage": "Extracted text",
    "gatewayrequest": "Processing usage",
    "communicationcontext": "Imported message source context",
    "messageimageattachment": "Imported message attachment link",
    "messageimportfile": "Staged conversation attachment",
    "instagramthread": "Imported Instagram conversation",
    "instagramsource": "Instagram export page membership",
    "instagramreview": "Instagram import review",
    "instagramstagedfile": "Staged Instagram file",
    "screenshotimportreview": "Screenshot import review",
    "screenshotmessagecontext": "Screenshot message context",
    "screenshotmessagesource": "Screenshot message region",
    "conversationmessagegroup": "Conversation match",
    "conversationmessagemembership": "Conversation match membership",
    "callevidenceattachment": "Retained call material",
    "callhistoryimport": "Call history import",
    "callhistoryrow": "Call import review row",
    "callpersonlink": "Investigator call party link",
    "importantitem": "Important item",
    "importantnote": "Important item note",
    "tripaddressassessment": "Trip address assessment",
    "tripaddressassessmentsource": "Trip address observation link",
    "vehiclelocationgpslink": "miTrail GPS source link",
    "chatturn": "Evidence chat question and reply",
    "chatanalysisproposal": "Evidence chat analysis proposal",
    "extractionreuse": "Shared extraction request",
    "chatsource": "Chat review source",
    "chatmatch": "Chat match and citation",
    "evidencechat": "Evidence chat",
}


@dataclass
class DeletionPlan:
    items: list
    kind: str
    collector: Collector | None
    entries: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    fingerprint: str = ""
    blocker: str = ""
    analysis_count: int = 0
    affected_vehicle_ids: set = field(default_factory=set)
    message_source_updates: list = field(default_factory=list)
    refresh_message_ids: set = field(default_factory=set)
    clear_source_descriptions: set = field(default_factory=set)
    inventory_bytes: int = 0

    @property
    def item(self):
        return self.items[0]

    def revision(self, actor):
        return signing.dumps(self._identity(actor), salt=SALT)

    def _identity(self, actor):
        return [
            str(actor.pk),
            str(self.item.case_id),
            self.kind,
            sorted(str(item.pk) for item in self.items),
            self.fingerprint,
        ]

    def matches(self, revision, actor):
        try:
            return signing.loads(revision, salt=SALT) == self._identity(actor)
        except signing.BadSignature, TypeError, ValueError:
            return False


def _bounded_rows(rows, collector):
    results = list(rows[: collector.rows_left + 1])
    collector.reserve(len(results))
    return results


def _direct_run_ids(case_id, runs, selections, generation_ids, session_ids, collector):
    if len(selections) + len(generation_ids) + len(session_ids) <= 64:
        match = Q(pk__in=[])
        for kind, key in selections:
            match |= Q(inputs__contains=[{"kind": kind, "evidence_id": key}])
        for key in generation_ids:
            match |= Q(
                operation="journey_claims",
                parameters__contains={
                    "groups": [{"origin": "trip", "generation_id": key}]
                },
            )
        for key in session_ids:
            match |= Q(parameters__contains={"_saved_session_range": {"session": key}})
        return set(
            _bounded_rows(runs.filter(match).values_list("pk", flat=True), collector)
        )

    # Imported roots can have many source IDs. Compare their typed keys in
    # PostgreSQL without one containment predicate per key or loading run JSON.
    kinds, keys = zip(*selections, strict=True) if selections else ([], [])
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH selected(kind, key) AS (
                SELECT * FROM unnest(%s::text[], %s::text[])
            )
            SELECT r.id
            FROM core_analysisrun r
            WHERE r.case_id = %s AND (
                EXISTS (
                    SELECT 1 FROM jsonb_array_elements(r.inputs) AS source
                    JOIN selected
                      ON source->>'kind' = selected.kind
                     AND source->>'evidence_id' = selected.key
                )
                OR (
                    r.operation = 'journey_claims' AND EXISTS (
                        SELECT 1 FROM jsonb_array_elements(
                            COALESCE(r.parameters->'groups', '[]'::jsonb)
                        ) AS trip
                        WHERE trip->>'origin' = 'trip'
                          AND trip->>'generation_id' = ANY(%s::text[])
                    )
                )
                OR r.parameters->'_saved_session_range'->>'session' = ANY(%s::text[])
            )
            LIMIT %s
            """,
            (
                list(kinds),
                list(keys),
                case_id,
                list(generation_ids),
                list(session_ids),
                collector.rows_left + 1,
            ),
        )
        collector.reserve(cursor.rowcount)
        return {run_id for (run_id,) in cursor}


def _analysis_runs(case_id, selections, generation_ids, session_ids, collector):
    runs = AnalysisRun.objects.filter(case_id=case_id).order_by()
    ids = _direct_run_ids(
        case_id, runs, selections, generation_ids, session_ids, collector
    )
    pending = ids.copy()
    while pending:
        found = set()
        for batch in batched(pending, 1000, strict=False):
            results = runs.filter(pk__in=batch, result__isnull=False).values_list(
                "result__pk", flat=True
            )
            for result_ids in batched(results.iterator(), 64, strict=False):
                dependent = Q()
                for result_id in result_ids:
                    ref = {"result_id": str(result_id)}
                    dependent |= Q(inputs__contains=[ref]) | Q(
                        parameters__contains={"finding_refs": [ref]}
                    )
                found.update(
                    _bounded_rows(
                        runs.filter(dependent)
                        .exclude(pk__in=ids | found)
                        .values_list("pk", flat=True),
                        collector,
                    )
                )
        pending = found - ids
        ids.update(pending)
    return runs.filter(pk__in=ids).only("id", "case_id", "operation", "status")


def _record_rows(model, objects, using):
    """Fetch only inventory labels/identities, never original bodies or raw CSV JSON."""
    fields = {f.name for f in model._meta.fields}
    wanted = fields.intersection(
        {
            "title",
            "is_archived",
            "file",
            "permanent_key",
            "original_filename",
            "sha256",
            "audio_sha256",
            "kind",
            "operation",
            "status",
            "number",
            "source_row",
            "batch",
            "run",
            "result",
            "message",
            "evidence_kind",
            "evidence_id",
            "finding_result",
            "item_index",
            "chat_turn",
            "item",
        }
    )
    for rows in collected_querysets(model, objects, using):
        if model is DailyConversationReport:
            yield from rows.values(
                "id", "day", membership_omitted=Q(source_ids=[])
            ).iterator(chunk_size=500)
            continue
        yield from rows.values("id", *wanted).iterator(chunk_size=500)


def _hosted_deletion_entries(plan, collector):
    from core.models import HostedSearchIndex, HostedSearchItem

    indexes = HostedSearchIndex.objects.filter(
        case_key=plan.item.case_id, retired=False
    )
    if transaction.get_connection().in_atomic_block:
        indexes = indexes.select_for_update()
    active_ids = _bounded_rows(indexes.values_list("id", flat=True), collector)
    if not active_ids:
        return
    refresh_receipts = HostedSearchItem.objects.filter(
        source__index_id__in=active_ids,
        source__surface="original",
        source__kind="text-message",
        source__source_key__in=plan.refresh_message_ids,
    )
    for pk in refresh_receipts.values_list("pk", flat=True).iterator():
        yield {
            "action": "Refresh hosted passage",
            "type": "Cloudflare search passage",
            "name": "Refresh the surviving message from its current sources",
            "id": str(pk),
        }
    surfaces = {
        "analysisresult": "report",
        "analysisfinding": "finding",
        "extractedpassage": "passage",
        "callevidenceattachment": "attachment",
        "vehicletrip": "trip",
    }
    for model, objects in collector.data.items():
        kind = MODEL_KINDS.get(model)
        surface = "original" if kind else surfaces.get(model._meta.model_name)
        if surface is None:
            continue
        receipts = HostedSearchItem.objects.filter(
            source__index_id__in=active_ids, source__surface=surface
        )
        if kind:
            receipts = receipts.filter(source__kind=kind)
        for group in collected_querysets(model, objects, collector.using):
            for pk in (
                receipts.filter(source__source_key__in=group.values("pk"))
                .values_list("pk", flat=True)
                .iterator()
            ):
                yield {
                    "action": "Queue hosted removal",
                    "type": "Cloudflare search passage",
                    "name": "Private passage and indexing receipt",
                    "id": str(pk),
                }


def _record_name(model, row):
    if model is DailyConversationReport:
        name = f"Daily conversation report · {row['day']}"
        if row["membership_omitted"]:
            return f"{name} · possible source match from an older report"
        return name
    if model in MODEL_KINDS:
        return row["title"] + (" · Archived" if row["is_archived"] else "")
    if model is ImportantItem:
        if row["chat_turn"]:
            return f"Chat reply · {row['chat_turn']}"
        if row["finding_result"]:
            return f"Finding {row['item_index'] + 1} · result {row['finding_result']}"
        return f"{KIND_LABELS[row['evidence_kind']]} evidence · {row['evidence_id']}"
    if model is ImportantNote:
        return f"Note · important item {row['item']}"
    if model is AnalysisRun:
        operation = OPERATIONS.get(row["operation"])
        return (
            (operation.label if operation else "Analysis")
            + " · "
            + dict(AnalysisRun.Status.choices).get(row["status"], row["status"])
        )
    if model in (VehicleLocationImportRow, CallHistoryRow):
        return f"CSV review row {row['number']} · import {row['batch']}"
    if model._meta.model_name == "vehiclelocationgpslink":
        return f"miTrail Detailed History · CSV row {row['source_row']}"
    if model is CommunicationContext:
        return (
            f"Imported message context · row {row['source_row']} · "
            f"message {row['message']}"
        )
    if row.get("original_filename"):
        return row["original_filename"]
    if row.get("run"):
        return f"{model._meta.verbose_name} · analysis {row['run']}"
    if row.get("result"):
        return f"{model._meta.verbose_name} · result {row['result']}"
    return str(model._meta.verbose_name).capitalize()


def plan_deletion(item, kind):
    return plan_deletions([item], kind)


def _screenshot_message_ids(roots, case_id, collector):
    """Remove a derived message when its last image or sent-time source is deleted."""
    typed_sources = Q(pk__in=[])
    for kind, originals in roots.items():
        if originals:
            typed_sources |= Q(
                time_source_kind=kind,
                time_source_id__in=[item.pk for item in originals],
            )
    contexts = ScreenshotMessageContext.objects.filter(typed_sources)
    if contexts.exclude(case_id=case_id, message__case_id=case_id).exists():
        return None
    deleting = set(
        _bounded_rows(contexts.values_list("message_id", flat=True), collector)
    )
    if images := roots.get("image"):
        links = ScreenshotMessageSource.objects.filter(image__in=images)
        if links.exclude(case_id=case_id, message__case_id=case_id).exists():
            return None
        survivors = ScreenshotMessageSource.objects.filter(
            case_id=case_id,
            image__case_id=case_id,
            message_id=OuterRef("message_id"),
            source_sha256=F("image__sha256"),
        ).exclude(image__in=images)
        deleting.update(
            _bounded_rows(
                links.filter(~Exists(survivors))
                .order_by()
                .values_list("message_id", flat=True)
                .distinct(),
                collector,
            )
        )
    pending = deleting.copy()
    while pending:
        dependents = ScreenshotMessageContext.objects.filter(
            time_source_kind="text-message", time_source_id__in=pending
        )
        if dependents.exclude(case_id=case_id, message__case_id=case_id).exists():
            return None
        pending = set(
            _bounded_rows(
                dependents.exclude(message_id__in=deleting).values_list(
                    "message_id", flat=True
                ),
                collector,
            )
        )
        deleting.update(pending)
    return deleting


def _affected_message_groups(message_ids):
    groups = ConversationMessageGroup.objects.filter(
        Q(anchor_id__in=message_ids) | Q(memberships__message_id__in=message_ids)
    ).distinct()
    members = ConversationMessageMembership.objects.filter(
        group_id=OuterRef("pk")
    ).exclude(message_id__in=message_ids)
    representatives = order_message_group_members(
        members.filter(removed_at__isnull=True, message__is_archived=False)
    )
    return groups.annotate(
        has_survivors=Exists(members),
        representative=Subquery(representatives.values("message_id")[:1]),
    )


def _include_message_attachment_dependents(roots, kind, items, collector):
    attachments = MessageImageAttachment.objects.all()
    if kind in FILE_KINDS:
        selected = Q(**{f"{kind}__in": items})
        removed = selected
        if kind == "document":
            removed |= Q(context__source_document__in=items)
        surviving = attachments.filter(context__message_id=OuterRef("pk")).exclude(
            removed
        )
        empty_messages = KINDS["text-message"].objects.filter(
            ~Exists(surviving),
            image_source_anchor__isnull=False,
            pk__in=attachments.filter(selected).values("context__message_id"),
        )
        existing = {message.pk for message in roots.get("text-message", ())}
        roots.setdefault("text-message", []).extend(
            _bounded_rows(
                empty_messages.exclude(pk__in=existing).only("id", "case_id"), collector
            )
        )
    if kind in {"document", "text-message"}:
        source = (
            {"context__source_document__in": items}
            if kind == "document"
            else {"context__message__in": items}
        )
        for file_kind in FILE_KINDS:
            field = f"{file_kind}_id"
            surviving = attachments.filter(**{field: OuterRef(field)}).exclude(**source)
            removed = attachments.filter(~Exists(surviving), **source)
            unused = KINDS[file_kind].objects.filter(pk__in=removed.values(field))
            if file_kind == "image":
                unused = unused.filter(
                    ~Exists(
                        ScreenshotMessageSource.objects.filter(image_id=OuterRef("pk"))
                    )
                )
            elif file_kind == "audio":
                unused = unused.filter(voice_message__isnull=True)
            if file_kind == kind:
                unused = unused.exclude(pk__in=[item.pk for item in items])
            roots.setdefault(file_kind, []).extend(
                _bounded_rows(unused.only("id", "case_id", "file"), collector)
            )


def _include_voice_note_dependents(roots, kind, items, collector):
    if kind == "audio":
        messages = roots.setdefault("text-message", [])
        voice_messages = (
            KINDS["text-message"]
            .objects.filter(voice_note__in=items)
            .exclude(pk__in=[message.pk for message in messages])
            .only("id", "case_id")
        )
        messages.extend(_bounded_rows(voice_messages, collector))
    elif kind == "text-message":
        surviving = MessageImageAttachment.objects.filter(
            audio_id=OuterRef("pk")
        ).exclude(context__message__in=items)
        recordings = KINDS["audio"].objects.filter(
            ~Exists(surviving), voice_message__in=items
        )
        roots.setdefault("audio", []).extend(
            _bounded_rows(recordings.only("id", "case_id", "file"), collector)
        )


def plan_deletions(
    items, kind, *, row_limit=None, byte_limit=None, conversation_pair=None
):
    """Plan one evidence type within one case, collecting shared dependents once."""
    item = items[0]
    collector = BoundedCaseDelete(
        using=item._state.db,
        origin=item,
        force_collection=True,
        row_limit=DELETION_ROW_LIMIT if row_limit is None else row_limit,
    )
    plan = DeletionPlan(items, kind, collector)
    try:
        collector.reserve(len(items))
        return _inventory(
            plan,
            DELETION_BYTE_LIMIT if byte_limit is None else byte_limit,
            conversation_pair=conversation_pair,
        )
    except CaseDeletionBlocked as exc:
        plan.entries.clear()
        plan.blocker = str(exc)
        return plan
    except CaseDeletionTooLarge:
        return DeletionPlan(items, kind, None, blocker=DELETION_TOO_LARGE)


def _evidence_roots(plan):
    item, items, kind, collector = plan.item, plan.items, plan.kind, plan.collector
    if any(source.case_id != item.case_id for source in items):
        raise ValueError("A deletion plan must belong to one case.")

    surviving_contexts = None
    roots = {kind: list(items)}
    batches = []
    call_batches = []
    removed_contexts = CommunicationContext.objects.none()
    if kind == "document":
        batches = _bounded_rows(
            VehicleLocationImport.objects.filter(document__in=items).only(
                "id", "case_id"
            ),
            collector,
        )
        roots["vehicle-location"] = _bounded_rows(
            VehicleLocationEvidence.objects.filter(import_batch__in=batches).only(
                "id", "case_id"
            ),
            collector,
        )
        removed_contexts = CommunicationContext.objects.filter(
            source_document__in=items
        )
        surviving_contexts = (
            CommunicationContext.objects.filter(
                case_id=item.case_id,
                message_id=OuterRef("message_id"),
                source_document__case_id=item.case_id,
                source_sha256=F("source_document__sha256"),
            )
            .exclude(source_document__in=items)
            .order_by("source_document__is_archived", "created_at", "pk")
        )
        orphan_messages = removed_contexts.filter(~Exists(surviving_contexts))
        roots["text-message"] = _bounded_rows(
            KINDS["text-message"]
            .objects.filter(
                Q(pk__in=orphan_messages.values("message_id"))
                | Q(group_source__in=items)
            )
            .only("id", "case_id"),
            collector,
        )
        call_batches = _bounded_rows(
            CallHistoryImport.objects.filter(document__in=items).only("id", "case_id"),
            collector,
        )
        for call_kind in CALL_KINDS:
            roots[call_kind] = _bounded_rows(
                KINDS[call_kind]
                .objects.filter(import_row__batch__in=call_batches)
                .only("id", "case_id"),
                collector,
            )
    _include_message_attachment_dependents(roots, kind, items, collector)
    _include_voice_note_dependents(roots, kind, items, collector)
    screenshot_messages = _screenshot_message_ids(roots, item.case_id, collector)
    if screenshot_messages is None:
        raise CaseDeletionBlocked(CASE_CONFLICT)
    if screenshot_messages:
        messages = roots.setdefault("text-message", [])
        screenshot_messages.difference_update(obj.pk for obj in messages)
        messages.extend(
            KINDS["text-message"]
            .objects.filter(pk__in=screenshot_messages)
            .only("id", "case_id")
        )
    # Check source-linked roots before querying or displaying any private labels.
    if any(
        obj.case_id != item.case_id for objects in roots.values() for obj in objects
    ) or any(batch.case_id != item.case_id for batch in (*batches, *call_batches)):
        raise CaseDeletionBlocked(CASE_CONFLICT)
    for root_kind, objects in roots.items():
        model = KINDS[root_kind]
        ids = [obj.pk for obj in objects]
        if same_case_evidence(model.objects.filter(pk__in=ids)).count() != len(ids):
            raise CaseDeletionBlocked(CASE_CONFLICT)
    message_ids = [source.pk for source in roots.get("text-message", [])]
    _plan_message_updates(plan, message_ids, removed_contexts, surviving_contexts)
    return roots, batches, call_batches, removed_contexts, message_ids


def _plan_message_updates(plan, message_ids, removed_contexts, surviving_contexts):
    item, items, kind, collector = plan.item, plan.items, plan.kind, plan.collector
    if kind == "document":
        # Generated row descriptions fit well inside this prefix, including the
        # 64-character parser version. User descriptions can be much larger.
        replacements = (
            removed_contexts.filter(primary_message__isnull=False)
            .exclude(message_id__in=message_ids)
            .annotate(replacement=Subquery(surviving_contexts.values("pk")[:1]))
            .filter(replacement__isnull=False)
            .values_list(
                "message_id",
                "replacement",
                "source_document_id",
                "source_row",
                "parser_version",
                Substr("message__source_description", 1, 256),
            )
        )
        for (
            pk,
            replacement,
            document,
            row,
            parser,
            description,
        ) in _bounded_rows(replacements, collector):
            plan.message_source_updates.append((pk, replacement))
            plan.refresh_message_ids.add(pk)
            if description == source_row_description(document, row, parser):
                plan.clear_source_descriptions.add(pk)
    if kind in FILE_KINDS:
        plan.refresh_message_ids.update(
            _bounded_rows(
                MessageImageAttachment.objects.filter(
                    context__case_id=item.case_id, **{f"{kind}__in": items}
                )
                .exclude(context__message_id__in=message_ids)
                .order_by()
                .values_list("context__message_id", flat=True)
                .distinct(),
                collector,
            )
        )
    if kind == "image":
        plan.refresh_message_ids.update(
            _bounded_rows(
                ScreenshotMessageSource.objects.filter(
                    image__in=items, case_id=item.case_id
                )
                .exclude(message_id__in=message_ids)
                .order_by()
                .values_list("message_id", flat=True)
                .distinct(),
                collector,
            )
        )


def _affected_trips(plan, roots):
    item = plan.item
    vehicle_observation_ids = [
        source.pk for source in roots.get("vehicle-location", [])
    ]
    generations = VehicleTripGeneration.objects.filter(
        inputs__observation_id__in=vehicle_observation_ids
    ).distinct()
    if generations.exclude(case_id=item.case_id).exists():
        raise CaseDeletionBlocked(CASE_CONFLICT)
    if vehicle_observation_ids:
        # Active inputs can change queued work before it has recorded any inputs.
        # Archived inputs only affect current preparation if its generation is removed.
        plan.affected_vehicle_ids.update(
            VehicleLocationEvidence.objects.filter(
                pk__in=vehicle_observation_ids, is_archived=False
            ).values_list("vehicle_id", flat=True),
            generations.filter(state__current_generation_id=F("pk"))
            .order_by()
            .values_list("vehicle_id", flat=True),
        )
    return generations


def _message_matches(plan, message_ids):
    item, collector = plan.item, plan.collector
    empty_match_groups = ConversationMessageGroup.objects.none()
    surviving_matches = []
    if message_ids:
        affected_matches = _affected_message_groups(message_ids)
        if outside_case(affected_matches, item.case_id) or outside_case(
            ConversationMessageMembership.objects.filter(group__in=affected_matches),
            item.case_id,
        ):
            raise CaseDeletionBlocked(CASE_CONFLICT)
        empty_match_groups = affected_matches.filter(has_survivors=False)
        surviving_matches = _bounded_rows(
            affected_matches.filter(has_survivors=True).values_list(
                "pk", "anchor_id", "representative"
            ),
            collector,
        )
    return empty_match_groups, surviving_matches


def _conversation_reports(item, message_ids, conversation_pair):
    groupings = ConversationGrouping.objects.none()
    daily_reports = DailyConversationReport.objects.none()
    if message_ids:
        from phone.daily_conversations import daily_reports_for_deletion

        daily_reports = daily_reports_for_deletion(item.case, message_ids)
        if conversation_pair is not None:
            first, second = conversation_pair
            groupings = ConversationGrouping.objects.filter(
                first_person_id=first, second_person_id=second
            )
            daily_reports |= DailyConversationReport.objects.filter(
                pair__first_person_id=first, pair__second_person_id=second
            )
        if outside_case(daily_reports, item.case_id):
            raise CaseDeletionBlocked(CASE_CONFLICT)
    return daily_reports, groupings


def _marked_evidence(roots, generations):
    marked_evidence = Q()
    for root_kind, objects in roots.items():
        if objects:
            marked_evidence |= Q(
                evidence_kind=root_kind, evidence_id__in=[obj.pk for obj in objects]
            )
    if roots.get("vehicle-location"):
        # Removing a contributing original retires its whole trip generation.
        marked_evidence |= Q(
            evidence_kind="possible-trip",
            evidence_id__in=VehicleTrip.objects.filter(
                generation__in=generations
            ).values("pk"),
        )
    return marked_evidence


def _affected_chats(plan, roots, message_ids, marked_evidence, runs):
    item, items, kind, collector = plan.item, plan.items, plan.kind, plan.collector
    # Every derived surface retains its analysis result. Deleting one of its
    # inputs also deletes that result through the dependency walk above.
    removed_source_metadata = Q()
    if kind in {"document", "image"}:
        # An original message can survive a deleted dependency of an older citation.
        cited_messages = (
            ChatSource.objects.filter(case_id=item.case_id)
            .alias(
                dependency_ids=Func(
                    "locator",
                    Value(f'$.dependencies[*] ? (@.kind == "{kind}").id'),
                    function="jsonb_path_query_array",
                    output_field=JSONField(),
                )
            )
            .filter(
                dependency_ids__has_any_keys=[str(original.pk) for original in items]
            )
        )
        removed_source_metadata = Q(pk__in=cited_messages.values("pk"))
    affected_sources = ChatSource.objects.filter(
        marked_evidence
        | Q(result_id__in=runs.values("result__pk"))
        | removed_source_metadata
    )
    affected = Q(pk__in=affected_sources.values("turn_id"))
    from core.models import ChatSelectionMember

    selected_roots = Q()
    for root_kind, objects in roots.items():
        if objects:
            selected_roots |= Q(
                kind=root_kind, evidence_id__in=[obj.pk for obj in objects]
            )
    if selected_roots:
        # All later answers from this thread are included below, including
        # replies that reused the original selection for a new comparison.
        affected |= Q(
            pk__in=ChatSelectionMember.objects.filter(
                selected_roots, turn__case=item.case, turn__chat__case=item.case
            ).values("turn_id")
        )
    if message_ids:
        from core.evidence_chat.recorded import deletion_dependencies

        recorded_turns = list(
            deletion_dependencies(
                item.case, message_ids, check_candidates=collector.check_rows
            )
        )
        affected |= Q(pk__in=recorded_turns)
    affected_turns = ChatTurn.objects.filter(affected)
    # A follow-up may quote or paraphrase its earlier conversation.
    downstream = ChatTurn.objects.filter(
        Exists(
            affected_turns.filter(
                chat_id=OuterRef("chat_id"), ordinal__lte=OuterRef("ordinal")
            )
        )
    )
    return affected_turns, downstream


def _collect_imports(
    plan, batches, call_batches, removed_contexts, message_ids, collect_query
):
    kind, items, collector = plan.kind, plan.items, plan.collector
    if kind == "document" or message_ids:
        # A pending supplement would otherwise republish a deleted message
        # as a missing row from a surviving source page.
        affected = Q(document__communication_contexts__message_id__in=message_ids)
        if kind == "document":
            affected |= Q(document__in=items)
        collect_query(
            InstagramReview.objects.filter(
                thread_id__in=InstagramSource.objects.filter(affected).values(
                    "thread_id"
                ),
                state__in=(
                    InstagramReview.State.DRAFT,
                    InstagramReview.State.QUEUED,
                    InstagramReview.State.FAILED,
                ),
            )
        )
    if kind == "document":
        collect_query(removed_contexts)
        removed_pages = InstagramSource.objects.filter(document__in=items)
        remaining_pages = InstagramSource.objects.filter(
            thread_id=OuterRef("pk")
        ).exclude(document__in=items)
        collect_query(
            InstagramThread.objects.filter(
                ~Exists(remaining_pages), pk__in=removed_pages.values("thread_id")
            )
        )
    if kind == "image":
        collect_query(ScreenshotMessageSource.objects.filter(image__in=items))
    if batches:
        collector.collect(batches, fail_on_restricted=False)
    if call_batches:
        collector.collect(call_batches, fail_on_restricted=False)
    elif kind in CALL_KINDS:
        collect_query(
            CallPersonLink.objects.filter(
                row_id__in=KINDS[kind]
                .objects.filter(pk__in=[call.pk for call in items])
                .values("import_row_id")
            ),
        )


def _check_collected_records(plan):
    collector, item = plan.collector, plan.item
    # RESTRICT is retained on models. The explicit, confirmed plan includes the
    # dependent import records and evidence before resolving those restrictions.
    for model, objects in collector.data.items():
        collector.clear_restricted_objects_from_set(model, objects)
    restricted = [
        obj
        for fields in collector.restricted_objects.values()
        for objects in fields.values()
        for obj in objects
    ]
    if restricted:
        raise CaseDeletionBlocked(
            "Related material could not be included safely. "
            "Ask an operator to review its source links."
        )
    for model, objects in collector.data.items():
        if any(
            outside_case(rows, item.case_id)
            for rows in collected_querysets(model, objects, collector.using)
        ):
            raise CaseDeletionBlocked(CASE_CONFLICT)


def _inventory_updates(plan, surviving_matches, add_entry):
    collector, item = plan.collector, plan.item
    plan.counts["updates"] = 0
    for group_id, anchor_id, representative in surviving_matches:
        name = (
            f"Keep the match with message {representative}"
            if representative
            else "Keep the match in history with no active message"
        )
        add_entry(
            {
                "action": "Update",
                "type": "Conversation match",
                "name": name,
                "id": str(group_id),
                "anchor": str(anchor_id) if anchor_id else None,
                "representative": str(representative) if representative else None,
            }
        )
        plan.counts["updates"] += 1
    for pk in plan.clear_source_descriptions:
        add_entry(
            {
                "action": "Update",
                "type": "Imported message source description",
                "name": "Clear generated description of removed CSV row",
                "id": str(pk),
            }
        )
        plan.counts["updates"] += 1
    for message_id, context_id in plan.message_source_updates:
        add_entry(
            {
                "action": "Update",
                "type": "Imported message source context",
                "name": f"Use surviving source for message {message_id}",
                "id": str(context_id),
            }
        )
        plan.counts["updates"] += 1
    for (db_field, value), groups in collector.field_updates.items():
        removed = {obj.pk for obj in collector.data.get(db_field.model, [])}
        for group in groups:
            for rows in collected_querysets(db_field.model, group, collector.using):
                if outside_case(rows, item.case_id):
                    raise CaseDeletionBlocked(CASE_CONFLICT)
                for pk in (
                    rows.exclude(pk__in=removed).values_list("pk", flat=True).iterator()
                ):
                    add_entry(
                        {
                            "action": "Update",
                            "type": str(db_field.model._meta.verbose_name),
                            "name": f"Clear {db_field.verbose_name} reference",
                            "id": str(pk),
                            "field": db_field.name,
                            "value": value,
                        }
                    )
                    plan.counts["updates"] += 1


def _inventory_records(plan, add_entry):
    collector, item = plan.collector, plan.item
    private_files = []
    for model, objects in collector.data.items():
        for row in _record_rows(model, objects, collector.using):
            name = _record_name(model, row)
            label = (
                KIND_LABELS[MODEL_KINDS[model]] + " evidence"
                if model in MODEL_KINDS
                else INVENTORY_LABELS.get(
                    model._meta.model_name, str(model._meta.verbose_name).capitalize()
                )
            )
            entry = {
                "action": "Delete record",
                "type": label,
                "name": name,
                "id": str(row["id"]),
            }
            add_entry(entry)
            plan.counts["records"] += 1
            for field_name, storage_model in (
                ("file", model._meta.model_name),
                ("permanent_key", None),
            ):
                key = row.get(field_name)
                if not key:
                    continue
                if not case_storage_key(key, item.case_id, model_name=storage_model):
                    raise CaseDeletionBlocked(CASE_CONFLICT)
                if field_name == "permanent_key":
                    private_files.append(f"{row['id']}:{key}")
                    file_name = "Reserved Instagram publication copy, if present"
                else:
                    private_files.append(key)
                    file_name = row.get("original_filename") or (
                        "Generated " + row.get("kind", "file").replace("_", " ")
                    )
                add_entry(
                    {
                        "action": "Delete file",
                        "type": label,
                        "name": file_name,
                        "id": str(row["id"]),
                        "sha256": row.get("audio_sha256") or row.get("sha256", ""),
                    }
                )
                plan.counts["files"] += 1
    for entry in _hosted_deletion_entries(plan, collector):
        add_entry(entry)
    return private_files


def _inventory_retained_references(plan, roots, runs, add_entry):
    collector, item = plan.collector, plan.item
    evidence_keys = {
        (root_kind, obj.pk) for root_kind, objects in roots.items() for obj in objects
    }
    for root_kind, objects in roots.items():
        citations = SherlockReview.objects.filter(
            evidence_kind=root_kind, evidence_id__in=[obj.pk for obj in objects]
        )
        if outside_case(citations, item.case_id):
            raise CaseDeletionBlocked(CASE_CONFLICT)
        for citation in citations.only(
            "pk", "evidence_title", "evidence_id", "evidence_sha256"
        ).iterator():
            add_entry(
                {
                    "action": "Retain unavailable reference",
                    "type": "Sherlock review citation",
                    "name": citation.evidence_title,
                    "id": str(citation.pk),
                    "source_id": str(citation.evidence_id),
                    "sha256": citation.evidence_sha256,
                }
            )
    impacts = selection_deletion_impacts(
        item.case_id,
        evidence_keys,
        runs.values_list("result__pk", flat=True),
        collector=collector,
    )
    for impact in impacts:
        add_entry(
            {
                "action": "Retain unavailable references",
                "type": "Shared selection",
                "name": impact["name"],
                "id": impact["id"],
                "revision": impact["revision"],
                "members": impact["members"],
            }
        )


def _fingerprint_inventory(plan, private_files):
    plan.entries.sort(
        key=lambda row: (row["action"], row["type"], row["id"], row["name"])
    )
    digest = hashlib.sha256()
    for row in chain(plan.entries, sorted(private_files)):
        digest.update(json.dumps(row, sort_keys=True, default=str).encode())
        digest.update(b"\n")
    plan.fingerprint = digest.hexdigest()


def _inventory(plan, byte_limit, *, conversation_pair):
    item, collector = plan.item, plan.collector
    roots, batches, call_batches, removed_contexts, message_ids = _evidence_roots(plan)
    generations = _affected_trips(plan, roots)
    empty_match_groups, surviving_matches = _message_matches(plan, message_ids)
    daily_reports, groupings = _conversation_reports(
        item, message_ids, conversation_pair
    )
    sessions = ConversationSession.objects.filter(
        Q(members__message_id__in=message_ids)
        | Q(grouping__in=groupings)
        | Q(
            members__message_id__in=[pk for pk, _ in plan.message_source_updates],
            members__context_id_snapshot__in=removed_contexts.values("pk"),
        )
    ).distinct()
    if sessions.exclude(case_id=item.case_id).exists():
        raise CaseDeletionBlocked(CASE_CONFLICT)
    runs = _analysis_runs(
        item.case_id,
        {
            (root_kind, str(obj.pk))
            for root_kind, objects in roots.items()
            for obj in objects
        },
        {
            str(pk)
            for pk in _bounded_rows(generations.values_list("pk", flat=True), collector)
        },
        {
            str(pk)
            for pk in _bounded_rows(sessions.values_list("pk", flat=True), collector)
        },
        collector,
    )
    plan.analysis_count = runs.count()
    marked_evidence = _marked_evidence(roots, generations)
    affected_turns, downstream = _affected_chats(
        plan, roots, message_ids, marked_evidence, runs
    )

    def collect_query(rows):
        collector.collect(
            _bounded_rows(deletion_records(rows), collector), fail_on_restricted=False
        )

    try:
        for objects in roots.values():
            if objects:
                collector.collect(objects, fail_on_restricted=False)
        _collect_imports(
            plan, batches, call_batches, removed_contexts, message_ids, collect_query
        )
        collect_query(runs)
        collect_query(downstream)
        collect_query(
            EvidenceChat.objects.filter(
                pk__in=affected_turns.filter(ordinal=1).values("chat_id")
            ),
        )
        collect_query(generations)
        collect_query(daily_reports)
        collect_query(empty_match_groups)
        if message_ids or plan.message_source_updates:
            # Include every member of each affected session in the reviewed
            # inventory. An individual source deletion cannot shorten a session.
            individual_sessions = sessions.exclude(grouping__in=groupings)
            collect_query(
                ConversationSessionMember.objects.filter(
                    session__in=individual_sessions
                )
            )
            collect_query(individual_sessions)
            collect_query(groupings)
        # Evidence kinds have separate tables, so these targets use typed UUIDs.
        # Collect before the scope checks to detect inconsistent case links.
        collect_query(ImportantItem.objects.filter(marked_evidence))
    except ProtectedError:
        plan.blocker = (
            "Related material has a protected relationship. "
            "Ask an operator to review it."
        )
        return plan
    _check_collected_records(plan)

    def add_entry(entry):
        collector.reserve(1)
        plan.inventory_bytes += len(json.dumps(entry, default=str).encode()) + 1
        if plan.inventory_bytes > byte_limit:
            raise CaseDeletionTooLarge
        plan.entries.append(entry)

    _inventory_updates(plan, surviving_matches, add_entry)
    private_files = _inventory_records(plan, add_entry)
    _inventory_retained_references(plan, roots, runs, add_entry)
    _fingerprint_inventory(plan, private_files)
    return plan


@transaction.atomic
def execute_deletion(plan, actor):
    """Remove the reviewed inventory and invalidate affected trip preparation."""
    from core.case_search.index_hooks import delete_with_search_updates

    if plan.blocker or plan.collector is None or not actor.is_superuser:
        raise PermissionDenied
    case = get_case(actor, plan.item.case_id, lock=True)
    selected_count = len(plan.items)
    target = (
        f"{plan.item._meta.object_name}/{plan.item.pk}"
        if selected_count == 1
        else f"Case/{case.pk}"
    )
    DeletionReview.objects.filter(case=case).delete()
    ConversationDeletion.objects.filter(
        case=case, status=ConversationDeletion.Status.REVIEW
    ).update(status=ConversationDeletion.Status.FAILED, entries=[], notice=CHANGED)
    ConversationDeletion.objects.filter(
        case=case, status=ConversationDeletion.Status.DELETING
    ).update(entries=[])
    removes_messages = KINDS["text-message"] in plan.collector.data
    deleted_count, _ = delete_with_search_updates(plan.collector)
    if plan.message_source_updates:
        CommunicationContext.objects.bulk_update(
            [
                CommunicationContext(pk=context_id, primary_message_id=message_id)
                for message_id, context_id in plan.message_source_updates
            ],
            ["primary_message"],
            batch_size=500,
        )
    if plan.clear_source_descriptions:
        KINDS["text-message"].objects.filter(
            case=case, pk__in=plan.clear_source_descriptions
        ).update(source_description="")
    if plan.refresh_message_ids:
        from core.case_search.indexing import add_sources

        add_sources(case.pk, "message", plan.refresh_message_ids)
    if plan.affected_vehicle_ids:
        from geo.trip_processing import invalidate_vehicle_trips

        invalidate_vehicle_trips(actor, case, plan.affected_vehicle_ids)
    if removes_messages or plan.kind in {"document", "text-message"}:
        from phone.daily_tasks import wake_case_daily_analysis

        wake_case_daily_analysis(case.pk)
    transaction.on_commit(
        partial(
            logger.info,
            "event=evidence_deleted case_id=%s target=%s "
            "selected_count=%s deleted_count=%s",
            case.pk,
            target,
            selected_count,
            deleted_count,
        )
    )


class ReviewedDeletionEntries:
    def __init__(self, review):
        self.review = review

    def count(self):
        return self.review.entry_count

    def __getitem__(self, page_slice):
        return self.review.page_entries


def load_deletion_review(request, case, item, kind):
    reviewed = request.GET.get("review_revision")
    if not reviewed or not request.GET.get("review_page"):
        return None
    try:
        page = int(request.GET["review_page"])
    except ValueError:
        return None
    if not 1 <= page < 2**31 or _review_in_flight(case):
        return None
    review = (
        DeletionReview.objects.filter(
            case=case,
            actor=request.user,
            kind=kind,
            evidence_id=item.pk,
            expires_at__gt=timezone.now(),
            versions=JSONObject(
                **{
                    name: F(f"case__activity__{name}")
                    for name in case.activity.versions()
                }
            ),
        )
        .defer("pages")
        .annotate(page_entries=F(f"pages__{page - 1}"))
        .first()
    )
    if review and review.page_entries:
        plan = DeletionPlan(
            [item],
            kind,
            None,
            entries=ReviewedDeletionEntries(review),
            counts=review.counts,
            fingerprint=review.fingerprint,
            analysis_count=review.analysis_count,
        )
        if plan.matches(reviewed, request.user):
            return plan
    return None


@transaction.atomic
def save_deletion_review(case, actor, plan):
    if plan.blocker or len(plan.entries) <= REVIEW_PAGE_SIZE:
        return
    versions = case.activity.versions()
    current = get_case(actor, case.pk, lock=True)
    # The joined activity row can have been read before waiting for the case lock.
    current.activity.refresh_from_db()
    if current.activity.versions() != versions or _review_in_flight(current):
        return
    now = timezone.now()
    DeletionReview.objects.filter(case=case, expires_at__lte=now).delete()
    expires_at = now + timedelta(minutes=10)
    review, _ = DeletionReview.objects.update_or_create(
        case=case,
        actor=actor,
        kind=plan.kind,
        evidence_id=plan.item.pk,
        defaults={
            "fingerprint": plan.fingerprint,
            "versions": versions,
            "counts": dict(plan.counts),
            "analysis_count": plan.analysis_count,
            "entry_count": len(plan.entries),
            "pages": [
                list(page)
                for page in batched(plan.entries, REVIEW_PAGE_SIZE, strict=False)
            ],
            "expires_at": expires_at,
        },
    )
    expire_deletion_review.using(run_after=expires_at).enqueue(str(review.pk))


def _review_in_flight(case):
    # Gateway usage can be added while a run or chat turn is already active,
    # without moving its activity revision again until the stage completes.
    return AnalysisRun.objects.filter(case=case, status="running").exists() or (
        ChatTurn.objects.filter(case=case, status="running").exists()
    )


def deletion_review_context(request, plan):
    reviewed = request.GET.get("review_revision")
    changed = bool(reviewed and not plan.matches(reviewed, request.user))
    page = Paginator(plan.entries, REVIEW_PAGE_SIZE).get_page(
        1 if changed else request.GET.get("review_page")
    )
    params = request.GET.copy()
    params.pop("download", None)
    params["review_revision"] = plan.revision(request.user)
    links = {}
    for label, number in (
        ("previous", page.previous_page_number() if page.has_previous() else None),
        ("next", page.next_page_number() if page.has_next() else None),
    ):
        if number is not None:
            params["review_page"] = number
            links[label] = "?" + params.urlencode()
    params.pop("review_page", None)
    params["download"] = "manifest"
    return {
        "deletion_plan": plan,
        "deletion_page": page,
        "deletion_links": links,
        "deletion_download_url": "?" + params.urlencode(),
        "deletion_revision": plan.revision(request.user),
        "inventory_changed": CHANGED if changed and request.method == "GET" else "",
    }


def deletion_manifest_response(plan):
    payload = {
        "schema": "pandect.evidence-deletion.v1",
        "case_id": str(plan.item.case_id),
        "fingerprint": plan.fingerprint,
        "evidence_id": str(plan.item.pk),
        "counts": dict(plan.counts),
        "entries": plan.entries,
    }
    # Linux WebKit can render JSON attachments inline; use a download MIME type.
    response = StreamingHttpResponse(
        json.JSONEncoder().iterencode(payload), content_type="application/octet-stream"
    )
    response["Content-Disposition"] = (
        f'attachment; filename="deletion-{plan.item.pk}.json"'
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def get_deletion_target(actor, case_id, kind, evidence_id, *, lock=False):
    case = get_case(actor, case_id, lock=lock)
    if not actor.is_superuser:
        raise PermissionDenied("Only superusers can permanently delete evidence.")
    rows = deletion_records(scoped_evidence(case, kind), "title")
    if lock:
        rows = rows.select_for_update(of=("self",))
    try:
        return case, rows.get(pk=evidence_id)
    except KINDS[kind].DoesNotExist, ValueError:
        raise Http404("Evidence not found.") from None


def selection_deletion_impacts(case_id, evidence_keys, result_ids, *, collector):
    """Inventory references that will remain as unavailable selection members."""
    evidence_keys = {(kind, str(key)) for kind, key in evidence_keys}
    result_ids = {str(value) for value in result_ids}
    candidates = SavedSelection.objects.filter(case_id=case_id)
    collector.check_rows(candidates)
    for selection in candidates.only("pk", "name", "revision", "members").iterator(
        chunk_size=4
    ):
        affected = []
        for index, member in enumerate(selection.members):
            source = member.get("source", {})
            if (
                (source.get("kind"), source.get("evidence_id")) in evidence_keys
                or source.get("result_id") in result_ids
                or member.get("result_id") in result_ids
            ):
                affected.append({"index": index, "reference": member})
        if affected:
            yield {
                "id": str(selection.pk),
                "name": selection.name,
                "revision": selection.revision,
                "members": affected,
            }
