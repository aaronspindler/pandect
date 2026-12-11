"""Case-scoped navigation between retained files and their messages."""

from django.core.paginator import Paginator
from django.db.models import F, Q

from core.evidence.queries import scoped_evidence
from phone.conversations import message_url
from phone.instagram_navigation import instagram_thread_url
from phone.instagram_parser import PARSER_VERSION
from phone.models import MessageImageAttachment


def _occurrences(case):
    return MessageImageAttachment.objects.filter(
        Q(image__case=case) | Q(audio__case=case) | Q(document__case=case),
        context__case=case,
        context__source_document__case=case,
        context__source_sha256=F("context__source_document__sha256"),
        context__message__in=scoped_evidence(case, "text-message"),
    )


def attach_message_attachments(case, messages, *, context_ids=None):
    by_id = {message.pk: message for message in messages}
    recording_ids = {message.voice_note_id for message in by_id.values()} - {None}
    recordings = scoped_evidence(case, "audio").in_bulk(recording_ids)
    for message in by_id.values():
        message.imported_attachments = []
        message.archived_attachment_count = 0
        message.voice_recording = recordings.get(message.voice_note_id)
    selected = _occurrences(case)
    if context_ids is not None:
        selected = selected.filter(context_id__in=context_ids)
    occurrences = (
        selected.filter(context__message_id__in=by_id)
        .select_related("image", "audio", "document", "context")
        .only(
            "context__message_id",
            "context__parser_version",
            "kind",
            "part",
            "image__is_archived",
            "audio__is_archived",
            "document__is_archived",
            "image__original_filename",
            "audio__original_filename",
            "document__original_filename",
        )
        .order_by("context__created_at", "context_id", "part", "pk")
    )
    for occurrence in occurrences:
        message = by_id[occurrence.context.message_id]
        if occurrence.evidence.is_archived:
            message.archived_attachment_count += 1
            continue
        occurrence.show_thumbnail = occurrence.evidence_kind == "image" and (
            occurrence.context.parser_version == PARSER_VERSION
            or occurrence.evidence.original_filename.lower().endswith(
                (".png", ".jpg", ".jpeg")
            )
        )
        message.imported_attachments.append(occurrence)


def voice_note_source(case, audio):
    message = (
        scoped_evidence(case, "text-message")
        .filter(voice_note=audio)
        .select_related("sender", "recipient")
        .defer("body")
        .first()
    )
    if message:
        message.url = message_url(case, message)
    return message


def message_attachment_sources(case, kind, evidence, page):
    occurrences = (
        _occurrences(case)
        .filter(**{kind: evidence})
        .select_related(
            "context__message", "context__source_document__instagram_source__thread"
        )
        .only(
            "part",
            "context__source_row",
            "context__source_document__title",
            "context__source_document__instagram_source__thread__case_id",
            "context__message__sender_id",
            "context__message__recipient_id",
            "context__message__title",
            "context__message__is_archived",
        )
        .order_by("context__source_row", "part", "pk")
    )
    sources = Paginator(occurrences, 25).get_page(page)
    for source in sources:
        instagram = getattr(source.context.source_document, "instagram_source", None)
        if instagram and instagram.thread.case_id == case.pk:
            source.url = instagram_thread_url(
                case, instagram.thread_id, message_id=source.context.message_id
            )
        else:
            source.url = message_url(case, source.context.message)
    return sources
