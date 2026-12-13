"""Bounded, verifiable message samples for transient comparisons and the pilot."""

from hashlib import sha256
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import F, Q, Value
from django.db.models.functions import Concat, Substr

from cases.permissions import get_case
from people.models import Person
from text.analysis.attributed_sources import check_writing_case_revision

MAX_PEOPLE = 12
MAX_CHOICES = 120
MAX_MESSAGES = 72
MAX_MESSAGE_CHARS = 2048
MAX_PERSON_CHARS = 24_000


def name_choices(senders, query, selected, focus):
    # Keep previous selections in view across name filters. The case-scoped
    # sender queryset validates every ID, including carried selections.
    pinned = {focus.pk} if focus else set()
    for value in selected[:MAX_PEOPLE]:
        if len(pinned) >= MAX_CHOICES:
            break
        try:
            pinned.add(UUID(value))
        except ValueError:
            continue
    if query:
        # Permit people with different names to appear together in a long roster.
        senders = senders.alias(full_name=Concat("first_name", Value(" "), "last_name"))
        matches = Q(pk__in=pinned)
        for part in query.split(",")[:MAX_PEOPLE]:
            if term := part.strip():
                matches |= (
                    Q(full_name__icontains=term)
                    | Q(email__icontains=term)
                    | Q(phone_number__icontains=term)
                )
        senders = senders.filter(matches)
    # Only the identity fields used by Person.__str__ belong in this selector.
    fields = ("first_name", "last_name", "email", "phone_number")
    if pinned:
        senders = senders.alias(is_selected=Q(pk__in=pinned)).order_by(
            "-is_selected", *Person._meta.ordering
        )
    return list(senders.only(*fields)[: MAX_CHOICES + 1])


def writing_conversation(message):
    if message.recipient_id:
        return ("pair", *sorted((message.sender_id, message.recipient_id)))
    # An export may contain multiple groups. Only an identified thread can
    # be compared as one conversation.
    thread = (message.native_thread or "").strip()
    return ("group", thread) if thread else None


def verify_writing_original(message, body):
    message.body = body
    if sha256(message.original_bytes()).hexdigest() != message.sha256:
        raise ValidationError(
            "A selected message could not be verified. "
            "Review the original evidence before comparing this sample."
        )


def require_current_writing_case(actor, case):
    current = get_case(actor, case.pk, edit=True)
    check_writing_case_revision(case, current)


def sample_messages(originals, body_chars, *, with_participants=False):
    """Fetch a bounded prefix and all original fields used for verification."""
    fields = (
        "pk",
        "title",
        "sha256",
        "sender_id",
        "recipient_id",
        "voice_note_id",
        "occurred_at",
        "group_source_id",
        "image_source_anchor",
    )
    if with_participants:
        originals = originals.select_related("sender", "recipient").annotate(
            source_parser=F("communication_context__parser_version")
        )
        fields += tuple(
            f"{relation}__{field}"
            for relation in ("sender", "recipient")
            for field in ("first_name", "last_name", "email", "phone_number")
        )
    return originals.only(*fields).annotate(
        excerpt=Substr("body", 1, body_chars),
        native_thread=F("communication_context__native_thread_id"),
    )


def sequence_messages(originals, body_chars):
    return sample_messages(originals, body_chars, with_participants=True).order_by(
        F("occurred_at").asc(nulls_last=True), "pk"
    )
