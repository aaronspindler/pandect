from urllib.parse import urlsplit
from uuid import UUID

from django.core.paginator import Paginator
from django.db.models import F
from django.db.models.functions import Substr
from django.utils import timezone
from django.utils.formats import date_format

from core.evidence.queries import scoped_evidence
from core.evidence.source_clocks import attach_message_dates
from core.evidence.types import CALL_KINDS
from phone.conversations import conversation_url
from phone.instagram_navigation import (
    instagram_document_source,
    instagram_source_url,
    instagram_thread_url,
)
from phone.instagram_parser import PARSER_VERSION
from phone.message_csv import imported_message_time
from phone.message_images import attach_message_attachments
from phone.models import CommunicationContext
from phone.reply_quotes import has_reply_quote
from phone.screenshot_presentation import attach_screenshot_provenance


def call_party_labels(call, *, reported_only=False):
    """Display both parties without treating a source identifier as a person."""
    if call.import_row_id is None:
        return str(call.sender), str(call.recipient)
    row = call.import_row
    if "Source number" in row.raw:
        sender = row.raw.get("Calling number") or "Unknown caller"
        recipient = row.raw.get("Called number") or "Unknown recipient"
    else:
        account = row.batch.source_label
        other = row.identifier or (
            "Unknown recipient" if row.direction == "outgoing" else "Unknown caller"
        )
        sender, recipient = (
            (other, account) if row.direction == "incoming" else (account, other)
        )
    if reported_only:
        return sender, recipient
    return (
        str(call.sender) if call.sender_id else sender,
        str(call.recipient) if call.recipient_id else recipient,
    )


def message_excerpt(body, *, voice_note=False):
    if voice_note:
        return "Voice note"
    excerpt = " ".join(body[:80].split()) or "Text message"
    if len(body) > 80:
        excerpt += "…"
    return excerpt


def message_destination(message):
    if message.recipient_id is None:
        return "Group chat"
    return str(message.recipient)


def message_time_label(instant, day=None):
    if day:
        return date_format(day, "d M Y") + " · Date only"
    if instant:
        return date_format(timezone.localtime(instant), "d M Y, H:i:s T")
    return "Time not recorded"


def _message_label(message, body):
    timestamp = message_time_label(
        None if message.date_only else message.occurred_at,
        message.recorded_day if message.date_only else None,
    )
    excerpt = message_excerpt(body, voice_note=message.voice_note_id is not None)
    return f"{excerpt} · {message.sender} · {timestamp}"


def message_evidence_label(case, message):
    attach_message_dates(case, [message])
    return _message_label(message, message.body)


def message_labels(case, message_ids):
    messages = (
        scoped_evidence(case, "text-message")
        .filter(pk__in=message_ids)
        .select_related("sender")
        .only(
            "occurred_at",
            "voice_note_id",
            "sender__first_name",
            "sender__last_name",
            "sender__email",
            "sender__phone_number",
        )
        .annotate(label_body=Substr("body", 1, 81))
    )
    attach_message_dates(case, messages)
    return {
        message.pk: _message_label(message, message.label_body) for message in messages
    }


def reader_context(
    case,
    kind,
    item,
    *,
    conversation_list_page=1,
    native_thread_page=None,
    native_reply_page=None,
    source_context_id=None,
    source_page=None,
    attachment_page=None,
    attachment_id=None,
    citation_url=None,
):
    context = {}
    if kind in CALL_KINDS:
        attachments = item.attachments.filter(case=case).select_related(
            "uploaded_by__historical_attribution"
        )
        if attachment_id is None and attachment_page is None and citation_url:
            fragment = urlsplit(citation_url).fragment
            if fragment.startswith("attachment-"):
                attachment_id = fragment.removeprefix("attachment-")
        if attachment_id:
            try:
                selected = attachments.filter(pk=UUID(attachment_id)).first()
            except ValueError:
                selected = None
            if selected:
                selected.transcript_preview = selected.transcript
            context["selected_call_attachment"] = True
            context["attachments"] = [selected] if selected else []
        else:
            previews = attachments.defer("transcript").annotate(
                transcript_preview=Substr("transcript", 1, 1201)
            )
            context["attachments"] = Paginator(previews, 10).get_page(attachment_page)
        if item.import_row_id:
            context["call_import_row"] = item.import_row
            context["reported_sender"], context["reported_recipient"] = (
                call_party_labels(item, reported_only=True)
            )
            context["call_person_links"] = (
                item.import_row.person_links.filter(person__case=case)
                .select_related("linked_by__historical_attribution", "person")
                .order_by("role")
            )
    if kind == "text-message":
        attach_screenshot_provenance(case, [item])
        attach_message_attachments(case, [item])
        context["display_title"] = message_evidence_label(case, item)
        if item.recipient_id and not item.is_archived:
            context["conversation_url"] = conversation_url(
                case, item, list_page=conversation_list_page
            )
        sources = CommunicationContext.objects.filter(
            case=case,
            message=item,
            source_document__case=case,
            source_sha256=F("source_document__sha256"),
        ).select_related("source_document")
        try:
            source_context_id = UUID(source_context_id)
        except ValueError, TypeError, AttributeError:
            source_context_id = None
        imported = (
            sources.filter(pk=source_context_id).first() if source_context_id else None
        )
        imported = imported or sources.filter(primary_message=item).first()
        context["communication_context"] = imported
        if imported:
            context["has_reply_quote"] = has_reply_quote(case, imported)
            if imported.parser_version == PARSER_VERSION:
                source = instagram_document_source(case, imported.source_document_id)
                if source:
                    context["conversation_url"] = instagram_thread_url(
                        case, source.thread_id, message_id=item.pk
                    )
                    context["instagram_source_url"] = instagram_source_url(
                        case, source, imported.source_row
                    )
                    context["instagram_thread_title"] = source.thread.title
            source_time = imported_message_time(imported)
            if not item.date_only and source_time and source_time != item.occurred_at:
                context["different_export_time"] = source_time
            source_cards = sources.only(
                "source_document__title", "source_document__is_archived", "source_row"
            ).order_by("created_at", "pk")
            context["message_sources"] = Paginator(source_cards, 25).get_page(
                source_page
            )
            if item.group_source_id:
                context["group_chat_label"] = imported.source_context.get(
                    "raw_fields", {}
                ).get("Chat Session")
            related = (
                CommunicationContext.objects.filter(
                    case=case,
                    source_document=imported.source_document,
                    message__in=scoped_evidence(case, "text-message"),
                )
                .select_related("message")
                .only("source_row", "message__title")
            )
            context["native_reply_candidates"] = (
                Paginator(
                    related.filter(native_message_id=imported.reply_to_id).order_by(
                        "source_row", "pk"
                    ),
                    25,
                ).get_page(native_reply_page)
                if imported.reply_to_id
                else []
            )
            context["native_thread_messages"] = (
                Paginator(
                    related.filter(native_thread_id=imported.native_thread_id).order_by(
                        "source_row", "pk"
                    ),
                    25,
                ).get_page(native_thread_page)
                if imported.native_thread_id
                else []
            )
    return context
