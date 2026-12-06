"""Resolve reviewed match targets and retain exact investigator decisions."""

from hashlib import sha256
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Q, Value, When
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from cases.permissions import get_case
from core.evidence.queries import scoped_direct_messages
from core.storage import canonical_bytes
from phone.grouping_models import ConversationPairRevision
from phone.message_group_models import (
    ConversationMessageGroup,
    ConversationMessageMembership,
)
from phone.models import CommunicationContext
from phone.screenshot_models import ScreenshotMessageSource

# Review at most one Conversations page of additional retained copies.
MATCH_COPY_LIMIT = 25


def _export_sources(case):
    return CommunicationContext.objects.filter(
        case=case,
        source_document__case=case,
        source_document__sha256=F("source_sha256"),
    )


def _image_sources(case):
    return ScreenshotMessageSource.objects.filter(
        case=case,
        image__case=case,
        image__sha256=F("source_sha256"),
        message__screenshot_context__case=case,
    )


def message_match_choices(case, sender_id, recipient_id):
    """Active direct records with retained import provenance, in one direction."""
    return scoped_direct_messages(case).filter(
        Q(Exists(_export_sources(case).filter(message_id=OuterRef("pk"))))
        | Q(Exists(_image_sources(case).filter(message_id=OuterRef("pk")))),
        is_archived=False,
        sender_id=sender_id,
        recipient_id=recipient_id,
    )


def _legacy_copies(case, sender_id, recipient_id, target):
    from phone.conversations import imported_contexts, matching_copy_groups

    imports = imported_contexts(case, pair=(sender_id, recipient_id)).filter(
        native_id_unique__isnull=True
    )
    candidates = imports.filter(message=target).values("native_message_id")
    matching = (
        matching_copy_groups(imports.filter(native_message_id__in=candidates))
        .order_by("native_message_id")
        .values("native_message_id", "representative")
        .first()
    )
    if matching is None:
        return target.pk, message_match_choices(case, sender_id, recipient_id).filter(
            pk=target.pk
        ).values("pk")
    return matching["representative"], imports.filter(
        native_message_id=matching["native_message_id"]
    ).values("message_id")


def _presented_versions(case, messages):
    ids = {message.pk for message in messages}
    exports = _export_sources(case).filter(message_id__in=ids).order_by("pk")
    images = _image_sources(case).filter(message_id__in=ids).order_by("pk")
    return {
        "messages": [
            [
                str(message.pk),
                message.sha256,
                str(message.transcript_day or ""),
                str(message.transcript_at or ""),
            ]
            for message in messages
        ],
        "exports": [
            [str(pk), str(document), checksum, archived]
            for pk, document, checksum, archived in exports.values_list(
                "pk",
                "source_document_id",
                "source_sha256",
                "source_document__is_archived",
            )
        ],
        "images": [
            [str(pk), str(image), checksum, archived]
            for pk, image, checksum, archived in images.values_list(
                "pk", "image_id", "source_sha256", "image__is_archived"
            )
        ],
    }


def order_message_group_members(queryset):
    """Prefer the reviewed anchor, retained export copies, then earlier members."""
    return queryset.order_by(
        Case(When(group__anchor_id=F("message_id"), then=Value(0)), default=Value(1)),
        "-is_anchor_copy",
        "created_at",
        "message_id",
    )


def resolve_message_match(case, sender_id, recipient_id, message_id):
    """Resolve the exact selected evidence and the transcript entry to review."""
    from phone.conversations import message_previews
    from phone.transcript import transcript_messages

    messages = transcript_messages(
        message_previews(message_match_choices(case, sender_id, recipient_id)), case
    )
    selected = messages.filter(pk=message_id).first()
    if selected is None:
        return None
    memberships = ConversationMessageMembership.objects.filter(
        removed_at__isnull=True,
        group__case=case,
        group__sender_id=sender_id,
        group__recipient_id=recipient_id,
    )
    selected_group = (
        memberships.filter(message=selected).values_list("group_id", flat=True).first()
    )
    aliases = None
    if selected_group is None:
        anchor_id, aliases = _legacy_copies(case, sender_id, recipient_id, selected)
        groups = list(
            memberships.filter(message_id__in=aliases)
            .order_by()
            .values_list("group_id", flat=True)
            .distinct()[:2]
        )
        if len(groups) > 1:
            return None
        selected_group = groups[0] if groups else None

    if selected_group:
        group = ConversationMessageGroup.objects.get(
            case=case, pk=selected_group, sender_id=sender_id, recipient_id=recipient_id
        )
        active_memberships = memberships.filter(
            group=group, message_id__in=messages.order_by().values("pk")
        )
        anchor_id = (
            order_message_group_members(active_memberships)
            .values_list("message_id", flat=True)
            .first()
        )
        if anchor_id is None:
            return None
    anchor = (
        selected if selected.pk == anchor_id else messages.filter(pk=anchor_id).first()
    )
    if anchor is None:
        return None
    alternates, additional_copies = [], False
    if aliases is not None:
        known_members = memberships.filter(group_id=selected_group).values("message_id")
        choices = messages.filter(pk__in=aliases).exclude(
            Q(pk=anchor_id) | Q(pk__in=known_members)
        )
        selected_is_alternate = selected.pk != anchor_id
        limit = MATCH_COPY_LIMIT - int(selected_is_alternate)
        copies = list(choices.exclude(pk=selected.pk).order_by("pk")[: limit + 1])
        additional_copies = len(copies) > limit
        alternates = ([selected] if selected_is_alternate else []) + copies[:limit]
        labels = {
            pk: (title, row)
            for pk, title, row in _export_sources(case)
            .filter(message_id__in=[copy.pk for copy in alternates])
            .order_by("message_id", "source_document_id", "source_row")
            .distinct("message_id")
            .values_list("message_id", "source_document__title", "source_row")
        }
        for copy in alternates:
            copy.export_title, copy.export_row = labels.get(copy.pk, ("", None))

    group_id = str(selected_group) if selected_group else ""
    data = {
        "group": group_id,
        "anchor": str(anchor.pk),
        "target": str(selected.pk),
        "alternates": [str(copy.pk) for copy in alternates],
    }
    presented = {record.pk: record for record in (anchor, selected, *alternates)}
    versions = _presented_versions(case, presented.values())
    return {
        "data": data,
        "version": sha256(canonical_bytes([data, versions])).hexdigest(),
        "anchor": anchor,
        "selected": selected,
        "alternates": alternates,
        "additional_copies": additional_copies,
    }


def touch_message_group_revision(group):
    """Invalidate transcript readers while preserving analysis source revisions."""
    first, second = sorted((group.sender_id, group.recipient_id))
    ConversationPairRevision.objects.update_or_create(
        case_id=group.case_id,
        first_person_id=first,
        second_person_id=second,
        defaults={"display_revision": uuid4()},
    )


def attach_message_match(case, message, decision):
    """Attach a prepared decision in the caller's locked approval transaction."""
    target = decision["data"]
    actor_id = (
        get_user_model()
        .objects.filter(pk=decision["actor"])
        .values_list("pk", flat=True)
        .first()
    )
    audit = {"matched_by_id": actor_id, "matched_at": parse_datetime(decision["at"])}
    pair = {
        "case": case,
        "sender_id": message.sender_id,
        "recipient_id": message.recipient_id,
    }
    if target["group"]:
        group = ConversationMessageGroup.objects.get(pk=target["group"], **pair)
    else:
        # A second ready candidate can point to the same existing message in
        # this approval. The case lock serializes all membership changes.
        group, _ = ConversationMessageGroup.objects.get_or_create(
            anchor_id=target["anchor"], **pair
        )
    identifiers = ([] if target["group"] else [target["anchor"]]) + target["alternates"]
    recorded = {
        str(pk)
        for pk in group.memberships.filter(
            message_id__in=identifiers, removed_at__isnull=True
        ).values_list("message_id", flat=True)
    }
    ConversationMessageMembership.objects.bulk_create(
        [
            ConversationMessageMembership(
                group=group, message_id=identifier, is_anchor_copy=True, **audit
            )
            for identifier in identifiers
            if identifier not in recorded
        ]
    )
    ConversationMessageMembership.objects.create(group=group, message=message, **audit)
    touch_message_group_revision(group)


@transaction.atomic
def remove_message_group_match(actor, case_id, message_id):
    """Remove a screenshot match while retaining the published evidence."""
    case = get_case(actor, case_id, edit=True, lock=True)
    member = (
        ConversationMessageMembership.objects.select_related("group")
        .filter(
            message_id=message_id,
            message__case=case,
            group__case=case,
            message__sender_id=F("group__sender_id"),
            message__recipient_id=F("group__recipient_id"),
            message__screenshot_context__case=case,
            removed_at__isnull=True,
            is_anchor_copy=False,
        )
        .first()
    )
    if member is None:
        raise ValidationError("Choose an active screenshot match in this case.")
    member.removed_by = actor
    member.removed_at = timezone.now()
    member.save(update_fields=("removed_by", "removed_at"))
    touch_message_group_revision(member.group)
    return member.group
