"""Read retained messages together without inventing native thread identity."""

from datetime import UTC, date, datetime
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages as flash
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, F, Max
from django.db.models.functions import TruncDate
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe
from django.views.decorators.vary import vary_on_headers

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.evidence.citation_navigation import citation_link, citation_navigation_context
from core.evidence.source_clocks import (
    attach_message_dates,
    message_event_clock,
    message_recorded_day,
    messages_on_recorded_day,
    timestamp_records,
)
from people.models import Person
from phone.conversation_analysis import (
    CONTEXT_PARAMETERS,
    conversation_analysis_context,
)
from phone.conversation_sessions import attach_session_groups
from phone.conversations import (
    active_pair_messages,
    conversation_list_page,
    conversation_url,
    imported_contexts,
    matching_copy_groups,
    message_previews,
    pair_messages,
    timeline_messages,
)
from phone.daily_conversations import daily_messages, daily_overview
from phone.daily_tasks import retry_daily_analysis
from phone.forms import ConversationDayForm, ConversationSearchForm
from phone.grouped_transcript import GroupedTranscript, transcript_revision
from phone.instance_views import conversation_instances
from phone.message_csv import imported_message_time
from phone.message_groups import remove_message_group_match
from phone.message_images import attach_message_attachments
from phone.models import InstagramThread
from phone.screenshot_presentation import attach_screenshot_provenance
from phone.transcript import (
    preceding_transcript_messages,
    transcript_days,
    transcript_messages,
)

MESSAGES_PER_PAGE = 50


def _transcript_key(message):
    return getattr(message, "confirmed_group_id", None) or message.pk


def _transcript_page_number(timeline, row_id):
    preceding = preceding_transcript_messages(timeline, row_id).count()
    return preceding // MESSAGES_PER_PAGE + 1


def _attach_transcript_sources(
    case,
    rows,
    contexts,
    groups,
    list_page,
    *,
    copy_contexts=None,
    copies_id=None,
    copy_page=None,
):
    if copy_contexts is None:
        copy_contexts = contexts
    visible_contexts = {
        context.message_id: context
        for context in contexts.filter(message_id__in=[row.pk for row in rows])
        .select_related("source_document")
        .only(
            "message_id",
            "source_document__title",
            "source_row",
            "native_message_id",
            "linked_existing",
        )
    }
    visible_groups = groups.filter(
        native_message_id__in={c.native_message_id for c in visible_contexts.values()}
    )
    group_sizes = {g["representative"]: g["copy_count"] for g in visible_groups}
    evidence_params = {"conversation_list_page": list_page} if list_page > 1 else {}
    for message in rows:
        message.copy_count = group_sizes.get(message.timeline_id, 1)
        message.imported_source = visible_contexts.get(message.pk)
        evidence_args = (case.pk, "text-message", message.pk)
        message.evidence_url = reverse(
            "core:evidence:detail", args=evidence_args, query=evidence_params
        )
        if message.imported_source:
            message.source_info_url = reverse(
                "core:evidence:detail",
                args=evidence_args,
                query=evidence_params | {"info": "1"},
                fragment="imported-source-context",
            )
            if message.copy_count > 1 and copies_id == str(message.timeline_id):
                confirmed = groups.filter(
                    native_message_id=message.imported_source.native_message_id
                )
                copies = (
                    copy_contexts.filter(
                        native_id_unique__isnull=True,
                        native_message_id__in=confirmed.values("native_message_id"),
                    )
                    .select_related("source_document")
                    .only("source_document__title", "source_row", "message_id")
                    .order_by(
                        "source_document__title", "source_document_id", "source_row"
                    )
                )
                message.copy_page = Paginator(copies, 25).get_page(copy_page)

    attach_message_dates(case, rows)
    attach_screenshot_provenance(case, rows)
    attach_message_attachments(case, rows)


@product_login_required
@require_safe
def conversation_list(request, case_id):
    case = get_case(request.user, case_id)
    threads = (
        InstagramThread.objects.filter(case=case, sources__document__case=case)
        .distinct()
        .order_by("-created_at", "pk")
    )
    instagram_page = Paginator(threads, 25).get_page(request.GET.get("instagram_page"))
    direct = active_pair_messages(case)
    pairs = (
        direct.order_by()
        .annotate(first_id=F("first_person"), second_id=F("second_person"))
        .values("first_id", "second_id")
        .annotate(
            message_count=Count("pk"),
            last_recorded_at=Max(message_event_clock(case)),
            last_day=Max(message_recorded_day(case, TruncDate("occurred_at"))),
        )
        .order_by(
            F("last_day").desc(nulls_last=True),
            F("last_recorded_at").desc(nulls_last=True),
            "first_id",
            "second_id",
        )
    )
    page = Paginator(pairs, 25).get_page(request.GET.get("page"))
    rows = list(page.object_list)
    people = Person.objects.filter(
        case=case,
        pk__in={row[key] for row in rows for key in ("first_id", "second_id")},
    ).in_bulk()
    for row in rows:
        if (
            row["last_recorded_at"]
            and timezone.localdate(row["last_recorded_at"]) != row["last_day"]
        ):
            row["last_recorded_at"] = None
        row["first_person"] = people[row["first_id"]]
        row["second_person"] = people[row["second_id"]]
        row["url"] = reverse(
            "phone:conversation_detail",
            kwargs={
                "case_id": case.pk,
                "first_person_id": row["first_id"],
                "second_person_id": row["second_id"],
            },
        )
        if page.number > 1:
            row["url"] += "?" + urlencode({"list_page": page.number})
    page.object_list = rows
    return render(
        request,
        "phone/conversation_list.html",
        case_context(case, request.user)
        | {
            "page_obj": page,
            "instagram_page": instagram_page,
            "nav_section": "analysis",
        },
    )


@product_login_required
@require_safe
def sms_estimate(request, case_id):
    """Only serve the calculator. Drafts, names, links and rates stay in the tab."""
    case = get_case(request.user, case_id, edit=True)
    pages = {}
    for name in ("page", "instagram_page"):
        number = conversation_list_page(request.GET.get(name))
        if number > 1:
            pages[name] = number
    return render(
        request,
        "phone/sms_estimate.html",
        case_context(case, request.user)
        | {
            "nav_section": "analysis",
            "back_url": reverse("phone:conversation_list", args=[case.pk], query=pages),
        },
    )


def _comparison_day_form(case, current_pair_ids, requested_pair, current_days):
    try:
        first, second = requested_pair.split(",")
        pair = tuple(sorted((UUID(first), UUID(second))))
    except ValueError:
        return None
    if pair == current_pair_ids:
        return None
    messages = pair_messages(case, *pair)
    if not messages.exists():
        return None
    timeline = GroupedTranscript(case, messages).timeline()
    form = ConversationDayForm(auto_id="compare_%s")
    form.set_days(
        sorted(
            set(current_days).union(
                transcript_days(transcript_messages(timeline, case))
            )
        )
    )
    return form


def _nearest_timed_message(timeline, case, instant):
    timed = timestamp_records(timeline, case, "text-message", "occurred_at").only(
        "occurred_at"
    )
    after = timed.filter(occurred_at__gte=instant).order_by("occurred_at", "pk").first()
    if after is not None and after.occurred_at == instant:
        return after
    before = (
        timed.filter(occurred_at__lt=instant).order_by("-occurred_at", "pk").first()
    )
    if after is None or (
        before is not None
        and instant - before.occurred_at <= after.occurred_at - instant
    ):
        return before
    return after


@product_login_required
@require_safe
def conversation_compare_pane(request, case_id, first_person_id, second_person_id):
    """Load one bounded transcript page at a logical message, clock, or calendar day."""
    case = get_case(request.user, case_id)
    first_id, second_id = sorted((first_person_id, second_person_id))
    first = get_object_or_404(Person, case=case, pk=first_id)
    second = get_object_or_404(Person, case=case, pk=second_id)
    revision = transcript_revision(case, first, second)
    if "revision" in request.GET and request.GET["revision"] != revision:
        return HttpResponse(status=409)

    try:
        focus = UUID(request.GET["focus"]) if "focus" in request.GET else None
        day = date.fromisoformat(request.GET["day"]) if "day" in request.GET else None
        instant = (
            datetime.fromisoformat(request.GET["at"]) if "at" in request.GET else None
        )
        if instant is not None:
            if instant.utcoffset() is None:
                raise ValueError
            instant = instant.astimezone(UTC)
            day = day or timezone.localdate(instant)
        if focus and (day or instant):
            raise ValueError
    except ValueError, OverflowError:
        return HttpResponseBadRequest("Invalid comparison position.")

    messages = pair_messages(case, first, second)
    display = GroupedTranscript(case, messages)
    timeline = display.timeline()
    transcript = transcript_messages(timeline, case)
    anchor = None
    match_id = None
    match_kind = "none"
    if focus:
        match_id, _ = display.display_target(focus, allow_group=True)
        anchor = get_object_or_404(timeline.only("occurred_at"), pk=match_id)
        match_kind = "focus"
    else:
        if instant is not None:
            anchor = _nearest_timed_message(timeline, case, instant)
            if anchor is not None:
                match_kind = "time"
        if anchor is None and day is not None:
            day_rows = (
                messages_on_recorded_day(timeline, case, day)
                if instant is not None or request.GET.get("recorded") == "1"
                else transcript.filter(transcript_day=day)
            )
            anchor = day_rows.only("occurred_at").first()
            if anchor is not None:
                match_kind = "day"
        if anchor is not None:
            match_id = anchor.pk

    page_number = request.GET.get("page")
    if anchor is not None:
        page_number = _transcript_page_number(transcript, match_id)
    paginator = Paginator(
        message_previews(transcript.select_related("sender", "recipient")),
        MESSAGES_PER_PAGE,
    )
    if not paginator.count:
        raise Http404("Conversation unavailable.")
    page = paginator.get_page(page_number)
    rows = list(page.object_list)
    for row in rows:
        row.timeline_id = row.pk
    _attach_transcript_sources(
        case,
        rows,
        display.contexts,
        display.copies,
        conversation_list_page(request.GET.get("list_page")),
    )
    page.object_list = rows
    if revision != transcript_revision(case, first, second) or (
        match_id is not None and not any(row.pk == match_id for row in rows)
    ):
        return HttpResponse(status=409)
    return render(
        request,
        "phone/conversation_compare_pane.html",
        {
            "case": case,
            "first_person": first,
            "second_person": second,
            "conversation_url": reverse(
                "phone:conversation_detail", args=(case.pk, first.pk, second.pk)
            ),
            "page_obj": page,
            "conversation_revision": revision,
            "match_id": _transcript_key(anchor) if anchor else None,
            "match_kind": match_kind,
        },
    )


def _daily_breakdown(request, case, first, second, day):
    if first.pk == second.pk or ("day" in request.GET and day is None):
        raise Http404("Daily breakdown not found.")
    list_page = conversation_list_page(request.GET.get("list_page"))
    query = {"tab": "daily"}
    if list_page > 1:
        query["list_page"] = list_page
    context = case_context(case, request.user) | {
        "first_person": first,
        "second_person": second,
        "daily_tab": True,
        "daily_query": query,
        "list_page": list_page,
        "nav_section": "analysis",
        "conversation_list_url": reverse(
            "phone:conversation_list",
            args=(case.pk,),
            query={"page": list_page} if list_page > 1 else {},
        ),
    }
    if day is None:
        focus_day = None
        if requested := request.GET.get("report_day"):
            try:
                focus_day = date.fromisoformat(requested)
            except ValueError:
                raise Http404("Daily report date not found.") from None
        context.update(
            daily_overview(
                case, first, second, request.GET.get("page"), focus_day=focus_day
            )
        )
    else:
        zone = case.reporting_timezone or "UTC"
        pair = (first, second)
        contexts = imported_contexts(case, pair=pair)
        groups = matching_copy_groups(contexts)
        timeline = timeline_messages(pair_messages(case, *pair), contexts, groups)
        selected = daily_messages(case, timeline, day)
        page = Paginator(
            message_previews(selected.select_related("sender", "recipient")),
            MESSAGES_PER_PAGE,
        ).get_page(request.GET.get("page"))
        rows = list(page.object_list)
        for message in rows:
            message.timeline_id = message.pk
            message.transcript_url = conversation_url(
                case, message, list_page=list_page
            )
        with timezone.override(zone):
            _attach_transcript_sources(case, rows, contexts, groups, list_page)
        page.object_list = rows
        return_page = conversation_list_page(request.GET.get("return_page"))
        context.update(
            page_obj=page,
            daily_day=day,
            daily_overview_query=query | {"page": return_page},
            daily_query=query | {"day": day.isoformat(), "return_page": return_page},
            reporting_timezone=zone,
        )
    return render(request, "phone/conversation_detail.html", context)


@product_login_required
@require_POST
def retry_conversation_day(request, case_id, first_person_id, second_person_id):
    case = get_case(request.user, case_id, edit=True)
    people = sorted((first_person_id, second_person_id))
    first = get_object_or_404(Person, case=case, pk=people[0])
    second = get_object_or_404(Person, case=case, pk=people[1])
    form = ConversationDayForm(request.POST)
    if first.pk == second.pk or not form.is_valid():
        raise Http404("Daily breakdown not found.")
    day = form.cleaned_data["day"]
    try:
        queued = retry_daily_analysis(request.user, case.pk, first, second, day)
    except AnalysisError as error:
        flash.error(request, error_message(error.code))
    else:
        if queued:
            flash.success(request, "Daily analysis queued.")
        else:
            flash.info(request, "There is no failed daily analysis to retry.")
    query = {
        "tab": "daily",
        "page": conversation_list_page(request.POST.get("page")),
    }
    list_page = conversation_list_page(request.POST.get("list_page"))
    if list_page > 1:
        query["list_page"] = list_page
    return redirect(
        reverse(
            "phone:conversation_detail",
            args=(case.pk, first.pk, second.pk),
            query=query,
            fragment=f"daily-{day.isoformat()}",
        )
    )


def _canonical_conversation(request, case, first, second):
    url = reverse(
        "phone:conversation_detail",
        kwargs={
            "case_id": case.pk,
            "first_person_id": second.pk,
            "second_person_id": first.pk,
        },
    )
    params = {
        key: request.GET[key]
        for key in (
            *CONTEXT_PARAMETERS,
            "focus",
            "tab",
            "instance",
            "full_summary",
            "message_page",
            "copies",
            "copy_page",
            "compare",
            "day",
            "return_page",
        )
        if key != "source_return" and request.GET.get(key)
    }
    return redirect(url + (f"?{urlencode(params)}" if params else ""))


def _transcript_page(request, case, display, timeline, query, day):
    """Locate the requested original, day or match within the grouped timeline."""
    visible_timeline = message_previews(
        timeline.select_related("sender", "recipient"), query
    )
    if query:
        hits = display.search_hits(timeline, query).only("occurred_at")
    selected = None
    representative = group_id = None
    selected_value = request.GET.get("message")
    target_value = selected_value or request.GET.get("focus")
    exact_messages = message_previews(
        transcript_messages(display.messages, case).select_related(
            "sender", "recipient"
        ),
        query,
    )
    if target_value:
        try:
            message_id = UUID(target_value)
        except ValueError:
            raise Http404("Message not found.") from None
        representative, group_id = display.display_target(
            message_id, allow_group=not selected_value
        )
        selected = get_object_or_404(
            exact_messages, pk=message_id if selected_value else representative
        )

    day_message = None
    match_page = None
    match_message = None
    for _attempt in range(2):
        anchor = None
        paginator = Paginator(visible_timeline, MESSAGES_PER_PAGE)
        page_number = request.GET.get("page")
        if query:
            match_page = Paginator(hits, 1).get_page(request.GET.get("match", 1))
            match_message = next(iter(match_page), None)
        jump_to_match = match_message is not None and not (
            selected or day is not None or page_number
        )
        if selected:
            # Rank the logical row, even when the URL names another retained copy.
            page_number = _transcript_page_number(timeline, representative)
        elif day is not None:
            day_message = (
                timeline.filter(transcript_day=day).only("occurred_at").first()
            )
            anchor = day_message
        elif jump_to_match:
            anchor = match_message
        if anchor is not None:
            page_number = _transcript_page_number(timeline, anchor.pk)
        page = paginator.get_page(page_number)
        rows = list(page.object_list)
        for message in rows:
            message.timeline_id = message.pk
        if selected is None:
            if anchor is not None and all(row.pk != anchor.pk for row in rows):
                continue
            break
        target = next(
            (i for i, row in enumerate(rows) if row.pk == representative), None
        )
        if target is not None:
            if selected.pk == representative:
                selected = rows[target]
            else:
                # Recheck membership before displaying a different original.
                if display.display_target(selected.pk) != (representative, group_id):
                    continue
                selected.timeline_id = representative
                selected.confirmed_group_id = group_id
                if group_id is None:
                    selected.transcript_day = rows[target].transcript_day
                    rows[target] = selected
            break
    else:
        raise Http404("Message unavailable. Reopen the conversation and try again.")

    open_search_source = jump_to_match and getattr(
        match_message, "confirmed_group_id", None
    )
    if open_search_source:
        selected = get_object_or_404(exact_messages, pk=match_message.match_source_id)
        selected.timeline_id = match_message.pk
        selected.confirmed_group_id = match_message.confirmed_group_id
        if selected.pk == match_message.pk:
            selected = next(row for row in rows if row.pk == selected.pk)
    page.object_list = rows
    if not selected_value and not open_search_source:
        selected = None
    return {
        "page_obj": page,
        "selected_message": selected,
        "focused_group": target_value if group_id and not selected_value else None,
        "focused_group_id": group_id,
        "day_message": day_message,
        "day_not_found": day is not None and day_message is None and selected is None,
        "match_page": match_page,
        "match_message": match_message,
        "jump_to_match": jump_to_match,
        "match_in_page": match_message is not None
        and any(row.timeline_id == match_message.pk for row in rows),
    }


def _transcript_navigation(request, page_context, query):
    list_page = conversation_list_page(request.GET.get("list_page"))
    search_params = {"list_page": list_page} if list_page > 1 else {}
    citation = citation_navigation_context(request)
    if citation:
        search_params["source_return"] = request.GET["source_return"]
    if request.GET.get("weak") == "1":
        search_params["weak"] = "1"
    if query:
        search_params.update(q=query, match=page_context["match_page"].number)
    params = request.GET.copy()
    params.pop("q", None)
    params.pop("match", None)
    params.pop("source_return", None)
    params.update(search_params)
    if (
        page_context["day_message"] is not None
        or page_context["jump_to_match"]
        or (request.GET.get("focus") and not request.GET.get("message"))
    ):
        params["page"] = page_context["page_obj"].number
    return list_page, citation, search_params, params


def _attach_export_time(selected, display):
    if (
        selected
        and not selected.date_only
        and selected.imported_source
        and selected.imported_source.linked_existing
    ):
        source = (
            display.contexts.filter(
                pk=selected.imported_source.pk,
                source_sha256=F("source_document__sha256"),
            )
            .only("source_context", "raw_timestamp", "timezone")
            .first()
        )
        if source:
            source_time = imported_message_time(source)
            if source_time and source_time != selected.occurred_at:
                selected.different_export_time = source_time


def _attach_match_links(case, pair, page_context, search_params):
    match_message = page_context["match_message"]
    selected = page_context["selected_message"]
    rows = page_context["page_obj"].object_list
    if match_message:
        match = selected or next(
            (row for row in rows if row.pk == match_message.pk), None
        )
        if match:
            origin = reverse(
                "phone:conversation_detail",
                args=(case.pk, pair[0].pk, pair[1].pk),
                query=search_params | {"message": match.pk},
                fragment=f"message-{match.timeline_id}",
            )
            back = (origin, case.pk, "Back to conversation match")
            match.evidence_url = citation_link(match.evidence_url, *back)
            if match.imported_source:
                match.source_info_url = citation_link(match.source_info_url, *back)


@product_login_required
@require_safe
@vary_on_headers("X-Pandect-Conversation-Page")
def conversation_detail(request, case_id, first_person_id, second_person_id):
    case = get_case(request.user, case_id)
    first = get_object_or_404(Person, case=case, pk=first_person_id)
    second = get_object_or_404(Person, case=case, pk=second_person_id)
    if first.pk > second.pk:
        return _canonical_conversation(request, case, first, second)
    day_form = ConversationDayForm(request.GET if "day" in request.GET else None)
    day = day_form.cleaned_data["day"] if day_form.is_valid() else None
    if request.GET.get("tab") == "instances":
        return conversation_instances(request, case, first, second, day_form, day)
    if request.GET.get("tab") == "daily":
        return _daily_breakdown(request, case, first, second, day)

    return _conversation_transcript(request, case, first, second, day_form, day)


def _conversation_transcript(request, case, first, second, day_form, day):
    search_form = ConversationSearchForm(request.GET if "q" in request.GET else None)
    query = search_form.cleaned_data["q"] if search_form.is_valid() else ""

    pair = (first, second)
    revision = transcript_revision(case, *pair)
    messages = pair_messages(case, *pair)
    display = GroupedTranscript(case, messages)
    timeline = transcript_messages(display.timeline(), case)
    page_context = _transcript_page(request, case, display, timeline, query, day)
    selected = page_context["selected_message"]
    rows = page_context["page_obj"].object_list
    list_page, citation, search_params, params = _transcript_navigation(
        request, page_context, query
    )
    evidence_rows = rows if selected is None or selected in rows else [*rows, selected]
    _attach_transcript_sources(
        case,
        evidence_rows,
        display.contexts,
        display.copies,
        list_page,
        copy_contexts=display.copy_contexts,
        copies_id=request.GET.get("copies"),
        copy_page=request.GET.get("copy_page"),
    )
    adjacent_page = request.headers.get("X-Pandect-Conversation-Page") == "1"
    compare_day_form = None
    if rows and not adjacent_page:
        days = transcript_days(timeline)
        day_form.set_days(days)
        if requested_pair := request.GET.get("compare"):
            compare_day_form = _comparison_day_form(
                case, (first.pk, second.pk), requested_pair, days
            )
    _attach_export_time(selected, display)
    _attach_match_links(case, pair, page_context, search_params)
    list_url = reverse(
        "phone:conversation_list",
        args=(case.pk,),
        query={"page": list_page} if list_page > 1 else {},
    )
    context = case_context(case, request.user) | {
        **citation,
        **page_context,
        "first_person": first,
        "second_person": second,
        "active_message_count": messages.count()
        if rows and not adjacent_page
        else None,
        "matched_source_query": search_params | {"message": selected.pk}
        if selected
        else {},
        "matched_sources": display.source_page(
            case,
            selected,
            request.GET.get("source_page"),
            list_page,
            request.GET.get("match_history_page"),
        )
        if selected and getattr(selected, "confirmed_group_id", None)
        else None,
        "day_form": day_form,
        "compare_day_form": compare_day_form,
        "search_form": search_form,
        "search_query": query,
        "search_params": search_params,
        "conversation_list_url": list_url,
        "list_page": list_page,
        "transcript_query": {
            key: params[key] for key in CONTEXT_PARAMETERS if params.get(key)
        },
        "page_query": urlencode(search_params),
        "nav_section": "analysis",
    }
    context.update(
        conversation_analysis_context(
            case,
            messages,
            evidence_rows,
            selected=selected,
            params=params,
            list_page=list_page,
        )
    )
    attach_session_groups(case, evidence_rows)
    current_revision = transcript_revision(case, *pair)
    context["conversation_revision"] = revision if revision == current_revision else ""
    template = "phone/conversation_detail.html"
    if adjacent_page:
        template += "#adjacent_page"
    return render(request, template, context)


@product_login_required
@require_POST
def remove_conversation_match(request, case_id, message_id):
    case = get_case(request.user, case_id, edit=True)
    message = get_object_or_404(active_pair_messages(case), pk=message_id)
    try:
        remove_message_group_match(request.user, case.pk, message.pk)
    except ValidationError as exc:
        flash.error(request, exc.messages[0])
    else:
        flash.success(request, "Message match removed.")
    return redirect(
        conversation_url(
            case,
            message,
            list_page=conversation_list_page(request.POST.get("list_page")),
        )
    )
