"""Case-scoped links to retained Instagram originals and transcripts."""

from django.db.models import F
from django.urls import reverse

from core.evidence.queries import scoped_evidence
from phone.instagram_parser import PARSER_VERSION
from phone.models import CommunicationContext, InstagramSource


def instagram_contexts(case):
    return CommunicationContext.objects.filter(
        case=case,
        message__in=scoped_evidence(case, "text-message"),
        source_document__case=case,
        source_document__instagram_source__thread__case=case,
        source_sha256=F("source_document__sha256"),
        parser_version=PARSER_VERSION,
    )


def instagram_document_source(case, document_id):
    return (
        InstagramSource.objects.filter(
            document_id=document_id, document__case=case, thread__case=case
        )
        .select_related("thread")
        .first()
    )


def instagram_thread_url(case, thread_id, *, message_id=None):
    return reverse(
        "phone:instagram_thread",
        args=(case.pk, thread_id),
        query={"message": message_id} if message_id else None,
        fragment=f"message-{message_id}" if message_id else None,
    )


def instagram_source_url(case, source, source_row):
    return reverse(
        "phone:instagram_source",
        args=(case.pk, source.thread_id, source.pk, source_row),
    )
