"""Case-scoped navigation between an imported attachment and its message."""

from django.core.paginator import Paginator
from django.db.models import F, Q

from core.evidence.queries import scoped_evidence
from phone.conversations import message_url
from phone.models import MessageImageAttachment


def _occurrences(case):
    return MessageImageAttachment.objects.filter(
        Q(image__case=case) | Q(audio__case=case) | Q(document__case=case),
        context__case=case,
        context__source_document__case=case,
        context__source_sha256=F("context__source_document__sha256"),
        context__message__in=scoped_evidence(case, "text-message"),
    )


def attach_message_attachments(case, messages):
    by_id = {message.pk: message for message in messages}
    for message in by_id.values():
        message.imported_attachments = []
    occurrences = (
        _occurrences(case)
        .filter(
            Q(image__is_archived=False)
            | Q(audio__is_archived=False)
            | Q(document__is_archived=False),
            context__message_id__in=by_id,
        )
        .select_related("image", "audio", "document", "context")
        .only(
            "context__message_id",
            "kind",
            "part",
            "image__original_filename",
            "audio__original_filename",
            "document__original_filename",
        )
        .order_by("context__created_at", "context_id", "part", "pk")
    )
    for occurrence in occurrences:
        occurrence.show_thumbnail = (
            occurrence.evidence_kind == "image"
            and occurrence.evidence.original_filename.lower().endswith(
                (".png", ".jpg", ".jpeg")
            )
        )
        by_id[occurrence.context.message_id].imported_attachments.append(occurrence)


def message_attachment_sources(case, kind, evidence, page):
    occurrences = (
        _occurrences(case)
        .filter(**{kind: evidence})
        .select_related("context__message", "context__source_document")
        .only(
            "part",
            "context__source_row",
            "context__source_document__title",
            "context__message__sender_id",
            "context__message__recipient_id",
            "context__message__title",
            "context__message__is_archived",
        )
        .order_by("context__source_row", "part", "pk")
    )
    sources = Paginator(occurrences, 25).get_page(page)
    for source in sources:
        source.url = message_url(case, source.context.message)
    return sources
