"""Project investigator-confirmed matches onto the conversation readers."""

from uuid import uuid5

from django.core.paginator import Paginator
from django.db.models import Case, Count, F, OuterRef, Q, Subquery, Value, When

from core.evidence.source_clocks import attach_message_dates
from phone.conversations import (
    conversation_url,
    matching_copy_groups,
    message_match_position,
    primary_message_contexts,
    timeline_messages,
)
from phone.grouping_models import ConversationPairRevision
from phone.message_groups import order_message_group_members
from phone.models import ConversationMessageMembership
from phone.transcript import transcript_messages


def transcript_revision(case, first, second):
    first_id, second_id = sorted((first.pk, second.pk))
    revision = (
        ConversationPairRevision.objects.filter(
            case=case, first_person_id=first_id, second_person_id=second_id
        )
        .values_list("revision", "display_revision")
        .first()
    )
    if revision is None:
        return uuid5(case.pk, f"{first_id}:{second_id}").hex
    source, display = revision
    return f"{source.hex}-{display.hex}" if display else source.hex


class GroupedTranscript:
    """Resolve the active display row while retaining exact original identities."""

    def __init__(self, case, messages):
        self.messages = messages
        self.contexts = primary_message_contexts(case, messages)
        self.members = ConversationMessageMembership.objects.filter(
            group__case=case,
            group__sender__case=case,
            group__recipient__case=case,
            removed_at__isnull=True,
            message_id__in=messages.order_by().values("pk"),
            message__sender_id=F("group__sender_id"),
            message__recipient_id=F("group__recipient_id"),
        )
        self.has_matches = self.members.exists()
        self.copy_contexts = self.contexts
        if self.has_matches:
            # Keep confirmed members out of inferred export copies. Excluding
            # them must not make an originally ambiguous native ID eligible.
            self.copy_contexts = self.contexts.exclude(
                message_id__in=self.members.values("message_id")
            )
            self.copies = matching_copy_groups(self.copy_contexts).filter(
                native_message_id__in=matching_copy_groups(self.contexts).values(
                    "native_message_id"
                )
            )
        else:
            self.copies = matching_copy_groups(self.copy_contexts)

    def _with_group(self, messages):
        return messages.annotate(
            confirmed_group_id=Subquery(
                self.members.filter(message_id=OuterRef("pk")).values("group_id")[:1]
            )
        )

    def timeline(self):
        legacy = timeline_messages(self.messages, self.copy_contexts, self.copies)
        if not self.has_matches:
            return legacy
        representatives = self.members.alias(
            display_message=Subquery(
                order_message_group_members(
                    self.members.filter(group_id=OuterRef("group_id"))
                ).values("message_id")[:1]
            )
        ).filter(message_id=F("display_message"))
        return self._with_group(self.messages).filter(
            Q(pk__in=representatives.values("message_id"))
            | Q(
                pk__in=legacy.order_by().values("pk"),
                confirmed_group_id__isnull=True,
            )
        )

    def grouped_originals(self, *, limit):
        """Return the original-to-display map or None when it exceeds the limit."""
        targets = {}
        if self.has_matches:
            first = {}
            for group_id, message_id in (
                order_message_group_members(self.members)
                .values_list("group_id", "message_id")
                .iterator()
            ):
                targets[message_id] = first.setdefault(group_id, message_id)
                if len(targets) > limit:
                    return None
        copies = dict(
            self.copies.values_list("native_message_id", "representative")[: limit + 1]
        )
        if len(copies) > limit:
            return None
        if copies:
            rows = self.copy_contexts.filter(
                native_id_unique__isnull=True,
                native_message_id__in=copies,
            )
            for pk, native_id in rows.values_list(
                "message_id", "native_message_id"
            ).iterator():
                targets[pk] = copies[native_id]
                if len(targets) > limit:
                    return None
        return targets

    def display_target(self, message_id, *, allow_group=False):
        if self.has_matches:
            group_id = (
                self.members.filter(message_id=message_id)
                .values_list("group_id", flat=True)
                .first()
            ) or (message_id if allow_group else None)
            if group_id:
                representative = (
                    order_message_group_members(self.members.filter(group_id=group_id))
                    .values_list("message_id", flat=True)
                    .first()
                )
                if representative:
                    return representative, group_id
        context_ids = self.copy_contexts.filter(
            message_id=message_id, native_id_unique__isnull=True
        ).values("native_message_id")
        representative = (
            self.copies.filter(native_message_id__in=context_ids)
            .order_by("native_message_id")
            .values_list("representative", flat=True)
            .first()
        )
        return representative or message_id, None

    def source_page(self, case, selected, page, list_page, history_page=None):
        group_id = selected.confirmed_group_id
        messages = (
            transcript_messages(
                self.messages.filter(
                    pk__in=self.members.filter(group_id=group_id).values("message_id")
                ),
                case,
            )
            .defer("body")
            .order_by(
                Case(When(pk=selected.timeline_id, then=Value(0)), default=Value(1)),
                "created_at",
                "pk",
            )
        )
        sources = Paginator(messages, 25).get_page(page)
        entries = list(sources.object_list)
        sources.object_list = entries
        attach_message_dates(case, entries)
        memberships = {
            member.message_id: member
            for member in self.members.filter(
                group_id=group_id, message_id__in=[item.pk for item in entries]
            ).select_related("matched_by__historical_attribution")
        }
        for item in entries:
            item.url = conversation_url(case, item, list_page=list_page)
            item.membership = memberships.get(item.pk)

        clocks = messages.order_by().aggregate(
            dates=Count("transcript_day", distinct=True),
            times=Count("transcript_at", distinct=True),
        )
        removed = (
            ConversationMessageMembership.objects.filter(
                group_id=group_id,
                group__case=case,
                message__case=case,
                message__sender_id=F("group__sender_id"),
                message__recipient_id=F("group__recipient_id"),
                removed_at__isnull=False,
            )
            .select_related(
                "removed_by__historical_attribution",
                "matched_by__historical_attribution",
            )
            .defer("message__body")
            .select_related("message")
            .order_by("-removed_at", "pk")
        )
        return {
            "page": sources,
            "different_times": clocks["dates"] > 1 or clocks["times"] > 1,
            "history": Paginator(removed, 25).get_page(history_page),
        }

    def search_hits(self, timeline, query):
        hits = timeline.alias(match_position=message_match_position(query))
        if not self.has_matches:
            return hits.filter(match_position__gt=0)
        matching_sources = self._with_group(
            self.messages.alias(position=message_match_position(query)).filter(
                position__gt=0
            )
        ).filter(confirmed_group_id=OuterRef("confirmed_group_id"))
        return hits.annotate(
            match_source_id=Case(
                When(match_position__gt=0, then=F("pk")),
                default=Subquery(matching_sources.order_by("pk").values("pk")[:1]),
            )
        ).filter(match_source_id__isnull=False)
