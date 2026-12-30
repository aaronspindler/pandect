"""Compare a literal supplied reply excerpt with a parent from the same CSV."""

from hashlib import sha256
from time import monotonic

from allauth.core import ratelimit
from django.db.models import F
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.analysis.passages import changed_passage_response
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.parsers import MAX_BYTES, preview_slot
from phone.analysis.deterministic.imessage import reply_rows
from phone.message_csv import IMESSAGE_PARSER_VERSION, WHATSAPP_PARSER_VERSION
from phone.models import CommunicationContext


def _active_rows(case):
    messages = active_at_cutoff(
        scoped_evidence(case, "text-message"), "text-message", None
    )
    return CommunicationContext.objects.filter(
        case=case,
        message__in=messages,
        source_document__case=case,
        source_document__is_archived=False,
        source_sha256=F("source_document__sha256"),
        parser_version__in=(IMESSAGE_PARSER_VERSION, WHATSAPP_PARSER_VERSION),
    ).select_related("source_document", "message")


def _excerpt(context):
    if not context.reply_to_id.strip() or not isinstance(context.source_context, dict):
        return None
    fields = context.source_context.get("raw_fields")
    quote = fields.get("Quoted text") if isinstance(fields, dict) else None
    return quote if isinstance(quote, str) and quote.strip() else None


def has_reply_quote(case, context):
    return bool(_excerpt(context)) and _active_rows(case).filter(pk=context.pk).exists()


def _matches(context, row):
    if not row or not context:
        return False
    number, start, end, raw = row
    message = context.message
    return (
        (number, start, end)
        == (context.source_row, context.source_start, context.source_end)
        and context.native_message_id == raw["Message ID"]
        and context.reply_to_id == raw["Replying to"]
        and context.raw_timestamp == raw["Message Date"]
        and isinstance(context.account_identifiers, dict)
        and context.account_identifiers.get("service") == raw.get("Service", "WhatsApp")
        and message.body == raw["Text"]
        and sha256(message.original_bytes()).hexdigest() == message.sha256
    )


def _comparison(quote, text):
    start = text.find(quote)
    if start < 0:
        return {"label": "Different wording", "text": text}
    if text.find(quote, start + 1) >= 0:
        return {"label": "Multiple matching passages", "text": text}
    end = start + len(quote)
    return {
        "label": "Full match" if text == quote else "Partial quotation",
        "before": text[:start],
        "match": quote,
        "after": text[end:],
        "start": start,
        "end": end,
    }


def _compare(case, context_id):
    source = get_object_or_404(_active_rows(case), pk=context_id)
    if not _excerpt(source):
        raise Http404
    if source.source_document.byte_size > MAX_BYTES:
        raise AnalysisError("preview_limit")
    row, other, count = reply_rows(source, monotonic() + 2)
    # The export may have taken time to read. Recheck the exact rows and both
    # messages after the checksum pass, including the selected secondary export.
    rows = _active_rows(case).filter(
        source_document_id=source.source_document_id,
        source_sha256=source.source_sha256,
        parser_version=source.parser_version,
    )
    reply = get_object_or_404(
        rows,
        pk=context_id,
        message_id=source.message_id,
        reply_to_id=source.reply_to_id,
    )
    if not _matches(reply, row):
        raise AnalysisError("source_changed")
    raw = row[3]
    quote = raw.get("Quoted text")
    if not quote or quote != _excerpt(reply):
        raise AnalysisError("source_changed")
    result = {"reply": reply, "quote": quote}
    if count > 1:
        return result | {"gap": "Multiple candidates"}
    if not other or row[0] == other[0]:
        return result | {"gap": "Parent unavailable"}
    parent = rows.filter(source_row=other[0]).first()
    if not _matches(parent, other):
        return result | {"gap": "Parent unavailable"}
    if parent.native_id_unique is False:
        return result | {"gap": "Multiple candidates"}
    fields = other[3]
    previous = fields.get("Previous text")
    return result | {
        "parent": parent,
        "parent_url": reverse(
            "core:evidence:detail",
            args=[case.pk, "text-message", parent.message_id],
            query={"source_context": parent.pk},
        ),
        "current": _comparison(quote, parent.message.body),
        "edited": fields.get("Edited Date"),
        "previous": _comparison(quote, previous) if previous else None,
    }


@product_login_required
@require_safe
def reply_quote(request, case_id, context_id):
    case = get_case(request.user, case_id)
    limited = ratelimit.consume_or_429(
        request, action="imessage_row_review", key=str(case.pk), limit_get=True
    )
    if limited is not None:
        return limited
    status = 200
    try:
        with preview_slot(request.user.pk, case.pk):
            comparison = _compare(case, context_id)
    except AnalysisError as error:
        status = {"preview_limit": 422, "preview_busy": 429}.get(error.code, 409)
        comparison = {"unavailable": status}
    if changed := changed_passage_response(request, case):
        return changed
    return render(
        request,
        "phone/reply_quote.html",
        case_context(case, request.user) | comparison | {"nav_section": "evidence"},
        status=status,
    )
