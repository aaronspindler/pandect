"""Inspect public channel originals and publish case decisions one post at a time."""

from uuid import UUID

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from cases.permissions import case_context, get_case, get_case_for_verified_user
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.message_json import message_source_row
from core.parsers import preview_slot, read_source

from .forms import TelegramReviewForm
from .models import PublicCapture, TelegramReview
from .telegram import (
    MAX_BYTES,
    PUBLIC_URL,
    ChannelError,
    compare_channels,
    read_channel,
)
from .telegram_reviews import decisions, supplied_media

PER_PAGE = 25


def _captures(case):
    return PublicCapture.objects.select_related("document").filter(
        case=case,
        document__case=case,
        document__original_filename__iendswith=".json",
        source_url__regex=PUBLIC_URL,
    )


def _read(capture):
    doc = capture.document
    raw, _ = read_source(Source(str(doc.pk), "document", doc), maximum=MAX_BYTES)
    return read_channel(raw), raw


def _current(request, capture, other=None, *, lock=False):
    # Storage can block. Check current access, including after waiting for writers.
    if lock:
        get_case(request.user, capture.case_id, edit=True, lock=True)
    case = get_case_for_verified_user(
        request.user.pk, capture.case_id, edit=request.method == "POST"
    )
    sources = _captures(case)
    if lock:
        sources = sources.select_for_update()

    def reload_source(item):
        return get_object_or_404(
            sources,
            pk=item.pk,
            document_id=item.document_id,
            document__sha256=item.document.sha256,
        )

    return case, reload_source(capture), reload_source(other) if other else None


def _error(request, capture, problem):
    case, capture, _ = _current(request, capture)
    context = case_context(case, request.user) | {"capture": capture}
    status = 400
    if isinstance(problem, ChannelError):
        reason = str(problem)
    elif problem.code == "input_limit":
        reason = "This review accepts up to 512 KiB. Choose a smaller export."
    elif problem.code == "preview_busy":
        reason = "Another preview is in progress. Try again shortly."
        status = 503
    else:
        reason = (
            "The original could not be verified. "
            "Check the retained file before trying again."
        )
        status = 409
    return render(
        request,
        "socialmedia/telegram.html",
        context | {"problem": reason},
        status=status,
    )


def _list_url(capture, page=1, other=None):
    query = {}
    if page > 1:
        query["page"] = page
    if other:
        query["compare"] = other.document_id
    return reverse(
        "core:evidence:telegram",
        args=[capture.case_id, capture.document_id],
        query=query,
    )


def _comparison(request, choices):
    if value := request.GET.get("compare"):
        try:
            pk = UUID(value)
        except ValueError:
            raise Http404 from None
        return get_object_or_404(choices, document_id=pk)


@product_login_required
@require_safe
def channel(request, case_id, evidence_id):
    case = get_case(request.user, case_id)
    sources = _captures(case)
    capture = get_object_or_404(sources, document_id=evidence_id)
    other = _comparison(request, sources.exclude(pk=capture.pk))
    try:
        with preview_slot(request.user.pk, case.pk):
            current, _ = _read(capture)
            if other:
                compared, _ = _read(other)
                counts = compare_channels(current, compared)
    except (AnalysisError, ChannelError) as problem:
        return _error(request, capture, problem)
    case, capture, other = _current(request, capture, other)
    context = case_context(case, request.user) | {"capture": capture}
    if other:
        context.update(
            other=other,
            compared=compared,
            counts=counts,
            swap_url=_list_url(other, other=capture),
        )
    else:
        context["choices"] = (
            _captures(case).exclude(pk=capture.pk).order_by("-collected_at", "pk")[:51]
        )
    page = Paginator(current.entries, PER_PAGE).get_page(request.GET.get("page"))
    latest = {
        r.source_row: r
        for r in decisions(case)
        .filter(capture=capture, source_row__in=[e.row for e in page])
        .select_related("person")
        .order_by("source_row", "-revision")
        .distinct("source_row")
    }
    for entry in page:
        entry.review = latest.get(entry.row)
    return render(
        request,
        "socialmedia/telegram.html",
        context | {"channel": current, "page": page},
    )


def _post_context(request, case, capture, channel, entry):
    history = (
        decisions(case)
        .filter(capture=capture, source_row=entry.row)
        .select_related("person", "reviewed_by")
        .order_by("-revision")
    )
    latest = history.first()
    context = case_context(case, request.user)
    context.update(
        capture=capture,
        channel=channel,
        entry=entry,
        latest=latest,
        history=Paginator(history, 10).get_page(request.GET.get("history_page")),
        related=decisions(case)
        .filter(channel_id=channel.id, post_id=entry.data["id"])
        .exclude(capture=capture)
        .select_related("capture__document")
        .order_by("capture", "source_row", "-revision")
        .distinct("capture", "source_row")[:11],
    )
    if (
        context["can_edit"]
        and entry.reviewable
        and not capture.document.is_archived
        and not context["history"].has_previous()
    ):
        context["form"] = TelegramReviewForm(
            request.POST if request.method == "POST" else None,
            actor=request.user,
            capture=capture,
            row=entry.row,
            latest=latest,
        )
    return context


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
def post(request, case_id, evidence_id, row):
    submit = request.method == "POST"
    case = get_case(request.user, case_id, edit=submit)
    capture = get_object_or_404(_captures(case), document_id=evidence_id)
    try:
        with preview_slot(request.user.pk, case.pk):
            current, raw = _read(capture)
            if not 1 <= row <= len(current.entries):
                raise Http404
            exact = message_source_row(raw, row, max_bytes=MAX_BYTES)
    except (AnalysisError, ChannelError) as problem:
        return _error(request, capture, problem)
    entry = current.entries[row - 1]
    status = 200
    with transaction.atomic():
        case, capture, _ = _current(request, capture, lock=submit)
        other = _comparison(request, _captures(case).exclude(pk=capture.pk))
        context = _post_context(request, case, capture, current, entry)
        if submit:
            form = context.get("form")
            if form and form.is_valid():
                latest = context["latest"]
                TelegramReview.objects.create(
                    case=case,
                    capture=capture,
                    source_row=row,
                    channel_id=current.id,
                    post_id=entry.data["id"],
                    revision=latest.revision + 1 if latest else 1,
                    person=form.cleaned_data["person"],
                    reason=form.cleaned_data["reason"],
                    reviewed_by=request.user,
                    reviewed_at=form.reviewed_at,
                )
                messages.success(request, "Decision saved.")
                if other:
                    return redirect(
                        reverse(
                            "core:evidence:telegram_post",
                            args=[case_id, evidence_id, row],
                            query={"compare": other.document_id},
                        )
                    )
                return redirect(request.path)
            status = 409 if not form or form.stale else 400
    context.update(
        exact=exact,
        media=supplied_media(capture, entry),
        pointer=f"/messages/{row - 1}",
        back_url=_list_url(capture, (row - 1) // PER_PAGE + 1, other=other)
        + f"#entry-{row}",
    )
    return render(request, "socialmedia/telegram_post.html", context, status=status)
