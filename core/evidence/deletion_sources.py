"""Select affected originals, attachments, imports and surviving message links."""

from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Substr

from cases.deletion import CaseDeletionBlocked, outside_case
from core.evidence.deletion_plan import CASE_CONFLICT, bounded_rows
from core.evidence.queries import same_case_evidence
from core.evidence.types import CALL_KINDS, FILE_KINDS, KINDS
from geo.models import (
    VehicleLocationEvidence,
    VehicleLocationImport,
    VehicleTripGeneration,
)
from phone.message_csv import source_row_description
from phone.message_groups import order_message_group_members
from phone.models import (
    CallHistoryImport,
    CallPersonLink,
    CommunicationContext,
    ConversationGrouping,
    ConversationMessageGroup,
    ConversationMessageMembership,
    DailyConversationReport,
    InstagramReview,
    InstagramSource,
    InstagramThread,
    MessageImageAttachment,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
)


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
        bounded_rows(contexts.values_list("message_id", flat=True), collector)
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
            bounded_rows(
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
            bounded_rows(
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
            bounded_rows(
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
                bounded_rows(unused.only("id", "case_id", "file"), collector)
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
        messages.extend(bounded_rows(voice_messages, collector))
    elif kind == "text-message":
        surviving = MessageImageAttachment.objects.filter(
            audio_id=OuterRef("pk")
        ).exclude(context__message__in=items)
        recordings = KINDS["audio"].objects.filter(
            ~Exists(surviving), voice_message__in=items
        )
        roots.setdefault("audio", []).extend(
            bounded_rows(recordings.only("id", "case_id", "file"), collector)
        )


def evidence_roots(plan):
    item, items, kind, collector = plan.item, plan.items, plan.kind, plan.collector
    if any(source.case_id != item.case_id for source in items):
        raise ValueError("A deletion plan must belong to one case.")

    surviving_contexts = None
    roots = {kind: list(items)}
    batches = []
    call_batches = []
    removed_contexts = CommunicationContext.objects.none()
    if kind == "document":
        batches = bounded_rows(
            VehicleLocationImport.objects.filter(document__in=items).only(
                "id", "case_id"
            ),
            collector,
        )
        roots["vehicle-location"] = bounded_rows(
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
        roots["text-message"] = bounded_rows(
            KINDS["text-message"]
            .objects.filter(
                Q(pk__in=orphan_messages.values("message_id"))
                | Q(group_source__in=items)
            )
            .only("id", "case_id"),
            collector,
        )
        call_batches = bounded_rows(
            CallHistoryImport.objects.filter(document__in=items).only("id", "case_id"),
            collector,
        )
        for call_kind in CALL_KINDS:
            roots[call_kind] = bounded_rows(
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
        ) in bounded_rows(replacements, collector):
            plan.message_source_updates.append((pk, replacement))
            plan.refresh_message_ids.add(pk)
            if description == source_row_description(document, row, parser):
                plan.clear_source_descriptions.add(pk)
    if kind in FILE_KINDS:
        plan.refresh_message_ids.update(
            bounded_rows(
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
            bounded_rows(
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


def affected_trips(plan, roots):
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


def message_matches(plan, message_ids):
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
        surviving_matches = bounded_rows(
            affected_matches.filter(has_survivors=True).values_list(
                "pk", "anchor_id", "representative"
            ),
            collector,
        )
    return empty_match_groups, surviving_matches


def conversation_reports(item, message_ids, conversation_pair):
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


def collect_imports(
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
