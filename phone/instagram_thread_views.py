"""Read one retained Instagram thread and its exact JSON source objects."""

from uuid import UUID

from django.core.paginator import Paginator
from django.db.models import F, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Substr
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.parsers import preview_slot, read_source
from phone.instagram_navigation import instagram_contexts, instagram_thread_url
from phone.instagram_parser import (
    MAX_PAGE_BYTES,
    InstagramImportError,
    instagram_source_row,
)
from phone.message_images import attach_message_attachments
from phone.models import InstagramSource, InstagramThread

MESSAGES_PER_PAGE = 50
PAGE_NUMBER = "source_document__instagram_source__page_number"


def _focus_page(rows, selection):
    try:
        message_id = UUID(selection)
    except AttributeError, TypeError, ValueError:
        return None
    anchor = (
        rows.filter(message_id=message_id)
        .values("message__occurred_at", PAGE_NUMBER, "source_row")
        .first()
    )
    if anchor is None:
        return None
    time = anchor["message__occurred_at"]
    page = anchor[PAGE_NUMBER]
    earlier_position = Q(**{f"{PAGE_NUMBER}__lt": page}) | Q(
        **{PAGE_NUMBER: page, "source_row__lt": anchor["source_row"]}
    )
    prior = Q(message__occurred_at=time) & earlier_position
    if time is not None:
        prior |= Q(message__occurred_at__lt=time)
    else:
        prior |= Q(message__occurred_at__isnull=False)
    return rows.filter(prior).count() // MESSAGES_PER_PAGE + 1


@product_login_required
@require_safe
def instagram_thread(request, case_id, thread_id):
    case = get_case(request.user, case_id)
    thread = get_object_or_404(InstagramThread.objects.filter(case=case), pk=thread_id)
    sources = thread.sources.filter(document__case=case).select_related("document")
    rows = instagram_contexts(case).filter(
        source_document__instagram_source__thread=thread,
        message__is_archived=False,
    )
    requested_page = request.GET.get("page") or _focus_page(
        rows, request.GET.get("message")
    )
    ordered = (
        rows.order_by(
            F("message__occurred_at").asc(nulls_last=True), PAGE_NUMBER, "source_row"
        )
        .select_related("message__sender", "source_document__instagram_source")
        .defer("message__body", "source_context", "attachments")
        .annotate(
            message_preview=Substr("message__body", 1, 1201),
            display_text_repaired=KeyTextTransform(
                "display_text_repaired", "source_context"
            ),
        )
    )
    page = Paginator(ordered, MESSAGES_PER_PAGE).get_page(requested_page)
    page.object_list = list(page.object_list)
    attach_message_attachments(
        case,
        [entry.message for entry in page.object_list],
        context_ids=[entry.pk for entry in page.object_list],
    )
    return render(
        request,
        "phone/instagram_thread.html",
        case_context(case, request.user)
        | {
            "thread": thread,
            "sources": sources.order_by("page_number"),
            "page_obj": page,
            "nav_section": "analysis",
        },
    )


@product_login_required
@require_safe
def instagram_source(request, case_id, thread_id, source_id, source_row):
    case = get_case(request.user, case_id)
    source = get_object_or_404(
        InstagramSource.objects.filter(
            thread_id=thread_id, thread__case=case, document__case=case
        ).select_related("thread", "document"),
        pk=source_id,
    )
    context = (
        instagram_contexts(case)
        .filter(source_document=source.document, source_row=source_row)
        .first()
    )
    try:
        with preview_slot(request.user.pk, case.pk):
            content, checksum = read_source(
                Source(str(source.document_id), "document", source.document),
                maximum=MAX_PAGE_BYTES,
            )
            pointer = f"/messages/{source_row - 1}"
            if context and (
                context.source_sha256 != checksum
                or context.source_context.get("json_pointer") != pointer
            ):
                raise AnalysisError("source_changed")
            object_text = instagram_source_row(content, source_row)
    except (AnalysisError, InstagramImportError) as exc:
        raise Http404("This original message is unavailable.") from exc
    return render(
        request,
        "phone/instagram_source.html",
        case_context(case, request.user)
        | {
            "source": source,
            "thread_url": instagram_thread_url(
                case,
                source.thread_id,
                message_id=context.message_id if context else None,
            ),
            "pointer": pointer,
            "checksum": checksum,
            "object_text": object_text,
            "nav_section": "analysis",
        },
    )
