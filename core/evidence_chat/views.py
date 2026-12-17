"""Case-scoped, progressively enhanced readers for saved evidence questions."""

from datetime import timedelta
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.execution import execution_confirmation, execution_destination
from core.important.reader import reader_context
from core.models.chat import ChatTurn, EvidenceChat
from ui.live import render_live

from . import activity, picker, selected, services
from .forms import FIRST_QUESTIONS, FOLLOW_UP_QUESTIONS, QuestionForm
from .search_scope import question_filters, review_restart_code

TURNS_PER_PAGE = 10


def _route_context(case, actor, *, turn=None, snapshot=None):
    if turn is not None and turn.include_archived:
        return {
            "unavailable": error_message("chat_archive_scope_retired"),
            "route_token": "",
        }
    if turn is not None and (code := review_restart_code(turn)):
        return {
            "unavailable": error_message(code),
            "route_token": "",
        }
    if turn is not None and "selected_evidence" in turn.plan:
        try:
            snapshot = selected.checked(turn).snapshot
        except AnalysisError:
            return {
                "unavailable": selected.UNAVAILABLE,
                "replace_selection": True,
                "route_token": "",
            }
    try:
        route = services.submission_route(case, turn=turn)
    except AnalysisError as exc:
        return {"unavailable": error_message(exc.code), "route_token": ""}
    execution, revision = route
    scope = [str(case.pk), revision]
    if snapshot is not None:
        scope.extend([str(actor.pk), str(turn.chat_id) if turn else "", snapshot])
    return {
        "selected_route": route,
        "route_token": execution_confirmation("chat.submit", scope, execution),
        "external_destination": execution_destination(execution),
    }


def _count_search(turn, actor, *, current):
    """Reuse the exact search filters without submitting another hosted query."""
    from core.case_search.exact import page_revision
    from core.case_search.sources import LABELS

    saved = turn.plan["exact_count"]
    filters = question_filters(turn)
    params = {"local_only": "1"}
    scope = ["All eligible case text"]
    if kind := filters.get("record_type"):
        params["type"] = kind
        scope = [LABELS[kind]]
    if saved.get("body_only"):
        params["body_only"] = "1"
        scope = ["Message bodies only"]
    if start := filters.get("start"):
        params["start"] = start.date().isoformat()
        scope.append(f"from {params['start']}")
    if end := filters.get("end"):
        params["end"] = (end.date() - timedelta(days=1)).isoformat()
        scope.append(f"through {params['end']}")
    if start or end:
        params["timezone"] = turn.plan.get("timezone", "UTC")
        scope.append(params["timezone"])
    query = {**params, "q": saved["query"]}
    verified = current and "records" in saved
    if verified:
        query["revision"] = page_revision(
            turn.case,
            actor,
            turn.plan["count_revision"],
            saved["query"],
            filters,
            body_only=saved["body_only"],
        )
    return {
        "scope": " · ".join(scope),
        "query": query["q"],
        "params": params,
        "url": reverse("core:search:results", args=[turn.case_id], query=query),
        "missing": saved.get("missing"),
        "verified": verified,
    }


def _row(request, case, turn):
    url = reverse("core:chat:reply", args=[case.pk, turn.chat_id, turn.pk])
    row = {"turn": turn, "url": url}
    if (
        turn.review_of_id
        and turn.review_of.case_id == case.pk
        and turn.review_of.chat_id == turn.chat_id
    ):
        row["deep_origin"] = reverse(
            "core:chat:reply", args=(case.pk, turn.chat_id, turn.review_of_id)
        )

    parent_check = getattr(turn, "approved_check", None)
    if (
        parent_check
        and parent_check.parent_id != turn.pk
        and parent_check.parent.case_id == case.pk
        and parent_check.parent.chat_id == turn.chat_id
    ):
        row["origin_reply"] = reverse(
            "core:chat:reply", args=[case.pk, turn.chat_id, parent_check.parent_id]
        )
    if turn.status == ChatTurn.Status.FAILED:
        row["error"] = error_message(turn.error_code)
    if turn.status != ChatTurn.Status.COMPLETE:
        if "selected_evidence" in turn.plan:
            try:
                row["selected_rows"] = selected.checked(turn, saved=True).rows
            except AnalysisError:
                row["withheld"] = selected.UNAVAILABLE
                return row
        return row | {"activity": activity.describe(turn)}
    answer = services.inspect_turn(turn)
    if turn.plan.get("exact_count") and "selected_evidence" not in turn.plan:
        row["count"] = _count_search(turn, request.user, current=answer is not None)
    if answer is None:
        code = review_restart_code(turn)
        return row | {
            "withheld": error_message(code)
            if code
            else "Reply unavailable because its sources could not be verified."
        }
    check = getattr(turn, "analysis_proposal", None)
    if (
        check
        and check.document.case_id == case.pk
        and (not check.run_id or check.run.case_id == case.pk)
    ):
        row["proposal"] = check
        if (
            check.continuation_id
            and check.continuation_id != turn.pk
            and check.continuation.case_id == case.pk
            and check.continuation.chat_id == turn.chat_id
        ):
            row["linked_reply"] = reverse(
                "core:chat:reply", args=[case.pk, turn.chat_id, check.continuation_id]
            )
    if turn.plan.get("agent_version"):
        row["update_submission"] = uuid4()
        from .checkpoints import evidence_versions

        row["newer_material"] = not answer.get("selected_rows") and turn.plan.get(
            "cutoff_versions"
        ) != evidence_versions(case)
    references = []
    claims = []
    support = turn.plan.get("claim_support", [])
    for index, claim in enumerate(answer.get("claims", ())):
        numbers = []
        for citation in claim["citations"]:
            if citation not in references:
                references.append(citation)
            numbers.append(
                {"number": references.index(citation) + 1, "citation": citation}
            )
        claims.append(
            {
                "text": claim["text"],
                "hypothesis": claim.get("hypothesis"),
                "quotes_original": claim.get("quotes_original"),
                "references": numbers,
                "support": support[index] if index < len(support) else None,
            }
        )
    return row | {
        "answer": answer,
        "selected_rows": answer.get("selected_rows"),
        "activity": activity.describe(turn),
        "claims": claims,
        "references": references,
        "important": reader_context(request, case, source_url=url, chat_turn=turn),
    }


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
def choose(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    data = request.POST
    action = data.get("action")
    tokens = picker.choices(data)
    question = data.get("question", "")
    if action == "summary":
        question = (
            "Summarize the selected evidence. Cite each claim and include "
            "conflicts and uncertainty."
        )
    context = case_context(case, request.user)
    form = QuestionForm(
        data if action == "send" else None, initial={"question": question}
    )
    context["form"] = form
    if action in {"review", "summary", "send"}:
        try:
            selection = selected.resolve(case, tokens)
            context.update(
                _route_context(case, request.user, snapshot=selection.snapshot)
            )
            context["selection"] = selection
            selected.check_question(question)
            if action == "send" and form.is_valid():
                if (
                    not context["route_token"]
                    or form.cleaned_data["route"] != context["route_token"]
                ):
                    raise ValidationError(
                        "The selection or destination changed. Review it again "
                        "before sending."
                    )
                turn = services.submit_turn(
                    request.user,
                    case.pk,
                    form.cleaned_data["question"],
                    submission_id=form.cleaned_data["submission_id"],
                    selected_evidence=selection.snapshot,
                    expected_route=context["selected_route"],
                )
                return redirect(
                    reverse(
                        "core:chat:detail",
                        args=[case.pk, turn.chat_id],
                        fragment=f"turn-{turn.pk}",
                    )
                )
        except (ValidationError, AnalysisError) as exc:
            context["problem"] = (
                error_message(exc.code)
                if isinstance(exc, AnalysisError)
                else " ".join(exc.messages)
            )
    if "selection" not in context:
        context["groups"], context["retained"] = picker.pages(case, data, tokens)
    return render(request, "core/evidence_chat/choose.html", context)


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
def chat(request, case_id, chat_id=None):
    writing = request.method == "POST"
    case = get_case(request.user, case_id, edit=writing)
    thread = get_object_or_404(EvidenceChat, case=case, pk=chat_id) if chat_id else None
    context = case_context(case, request.user)
    if context["can_edit"]:
        previous = (
            thread.turns.filter(case=case).order_by("-ordinal").first()
            if thread
            else None
        )
        if previous and "selected_evidence" in previous.plan:
            context["selected_evidence"] = previous.plan["selected_evidence"]
            context.update(_route_context(case, request.user, turn=previous))
        else:
            context.update(_route_context(case, request.user))
        form = QuestionForm(
            request.POST if writing else None,
            initial={"route": context["route_token"]},
            follow_up=thread is not None,
        )
        if writing and form.is_valid():
            try:
                if "choice" in request.POST:
                    raise ValidationError("Review the selection in a new chat first.")
                if (
                    not context["route_token"]
                    or form.cleaned_data["route"] != context["route_token"]
                ):
                    raise ValidationError(
                        "The processing destination changed. "
                        "Review the current setting and submit again."
                    )
                turn = services.submit_turn(
                    request.user,
                    case.pk,
                    form.cleaned_data["question"],
                    submission_id=form.cleaned_data["submission_id"],
                    chat_id=chat_id,
                    expected_route=context["selected_route"],
                    selected_evidence=context.get("selected_evidence"),
                )
            except (AnalysisError, ValidationError) as exc:
                form.add_error(
                    None,
                    error_message(exc.code) if isinstance(exc, AnalysisError) else exc,
                )
            else:
                return redirect(
                    reverse(
                        "core:chat:detail",
                        args=[case.pk, turn.chat_id],
                        fragment=f"turn-{turn.pk}",
                    )
                )
        if writing:
            # Preserve the question with a fresh destination on a corrected submission.
            form.data = form.data.copy()
            form.data["route"] = context["route_token"]
        context["form"] = form
    latest_turn = ChatTurn.objects.filter(case=case, chat_id=OuterRef("pk"))
    chats = (
        EvidenceChat.objects.filter(case=case)
        .annotate(
            last_asked_at=Subquery(
                latest_turn.order_by("-created_at").values("created_at")[:1]
            )
        )
        .order_by("-last_asked_at", "-pk")
    )
    active_turn = (
        bool(thread)
        and thread.turns.filter(
            case=case, status__in=(ChatTurn.Status.QUEUED, ChatTurn.Status.RUNNING)
        ).exists()
    )
    if (
        context.get("route_token")
        and not active_turn
        and "selected_evidence" not in context
    ):
        starters = FOLLOW_UP_QUESTIONS if thread else FIRST_QUESTIONS
        context["question_starters"] = starters
        if request.method == "GET" and (key := request.GET.get("starter")):
            for starter in starters:
                if starter.key == key:
                    form.initial["question"] = starter.question
                    break
    if thread is None:
        context["page_obj"] = Paginator(chats, 25).get_page(request.GET.get("page"))
        return render(request, "core/evidence_chat/index.html", context)
    turns = (
        thread.turns.filter(case=case)
        .select_related(
            "asked_by__historical_attribution",
            "case",
            "deeper_review",
            "review_of",
            "analysis_proposal__document",
            "analysis_proposal__run",
            "analysis_proposal__continuation",
            "approved_check__parent",
        )
        .order_by("ordinal")
    )
    paginator = Paginator(turns, TURNS_PER_PAGE)
    page = paginator.get_page(request.GET.get("page") or paginator.num_pages)
    rows = [_row(request, case, turn) for turn in page]
    if request.method == "GET" and context.get("route_token") and not active_turn:
        for row in rows:
            turn = row["turn"]
            if request.GET.get("again") == str(turn.pk) and row.get("error"):
                # Explicit review scope is already part of the saved question.
                form.initial.update(question=turn.question)
                break
            if (
                request.GET.get("wider") == str(turn.pk)
                and row.get("answer", {}).get("clarification")
                and turn.plan.get("stop_reason") == "review_intent_required"
            ):
                form.initial.update(question=turn.question, review="all")
    context.update(
        thread=thread,
        rows=rows,
        page_obj=page,
        recent_chats=chats[:10],
        active_turn=active_turn,
        pending=active_turn
        or any(
            row.get("proposal")
            and row["proposal"].status == "approved"
            and not row["proposal"].continuation_id
            for row in rows
        ),
    )
    return render_live(request, "core/evidence_chat/detail.html", context)


def _get_turn(case, chat_id, turn_id):
    return get_object_or_404(
        ChatTurn.objects.select_related("chat", "asked_by__historical_attribution"),
        pk=turn_id,
        case=case,
        chat_id=chat_id,
        chat__case=case,
    )


@product_login_required
@require_safe
def selection(request, case_id, chat_id, turn_id):
    from . import selections

    case = get_case(request.user, case_id)
    turn = _get_turn(case, chat_id, turn_id)
    if not turn.plan.get("recorded_selection") or services.inspect_turn(turn) is None:
        raise Http404("Matching records unavailable.")
    group = request.GET.get("group", "")
    groupings = selections.grouping_choices(turn.plan["recorded_selection"])
    if group and group not in groupings:
        raise Http404("Unknown selection grouping.")
    page = selections.page(turn, request.GET.get("page", 1), group)
    if page is None:
        raise Http404("Matching records unavailable.")
    return render(
        request,
        "core/evidence_chat/selection.html",
        case_context(case, request.user)
        | {
            "thread": turn.chat,
            "turn": turn,
            "page": page,
            "selection": turn.plan["recorded_selection"],
            "group": group,
            "groupings": groupings,
            "group_label": groupings.get(group, ""),
            "filters": selections.filter_labels(turn),
        },
    )


@product_login_required
@require_safe
def reply(request, case_id, chat_id, turn_id):
    from .usage import interaction_usage

    case = get_case(request.user, case_id)
    turn = _get_turn(case, chat_id, turn_id)
    row = _row(request, case, turn)
    preceding = turn.chat.turns.filter(case=case, ordinal__lt=turn.ordinal).count()
    context = case_context(case, request.user) | {
        "turn_page": preceding // TURNS_PER_PAGE + 1,
        "conversation_url": reverse(
            "core:chat:detail",
            args=[case.pk, turn.chat_id],
            query={"page": preceding // TURNS_PER_PAGE + 1},
            fragment=f"turn-{turn.pk}",
        ),
        "thread": turn.chat,
        "turn": turn,
        "row": row,
        "pending": turn.status in (ChatTurn.Status.QUEUED, ChatTurn.Status.RUNNING)
        or bool(
            row.get("proposal")
            and row["proposal"].status == "approved"
            and not row["proposal"].continuation_id
        ),
    }
    if "answer" in row:
        context["interaction_usage"] = interaction_usage(turn)
        if turn.mode == "full":
            context["matches_page"] = services.match_page(
                turn, request.GET.get("page", 1)
            )
            context["matches_citation_origin"] = reverse(
                "core:chat:reply",
                args=[case.pk, chat_id, turn_id],
                query={"page": context["matches_page"].number},
                fragment="matches",
            )
        if turn.gaps:
            context["gaps_page"] = services.gap_page(
                turn, request.GET.get("gaps_page", 1)
            )
    if context["can_edit"] and turn.status == ChatTurn.Status.FAILED:
        scope = turn if "selected_evidence" in turn.plan else None
        context.update(_route_context(case, request.user, turn=scope))
        context["active_turn"] = turn.chat.turns.filter(
            case=case, status__in=(ChatTurn.Status.QUEUED, ChatTurn.Status.RUNNING)
        ).exists()
        context["pending"] = context["active_turn"]
        if context["route_token"] and not context["active_turn"]:
            try:
                services.validate_retry(case, turn, context["selected_route"])
            except (AnalysisError, ValidationError) as exc:
                context["restart_reason"] = (
                    error_message(exc.code)
                    if isinstance(exc, AnalysisError)
                    else " ".join(exc.messages)
                )
            else:
                context["can_retry"] = True
    elif context["can_edit"] and (
        row.get("newer_material") or row.get("selected_rows")
    ):
        context.update(_route_context(case, request.user, turn=turn))
    return render_live(request, "core/evidence_chat/reply.html", context)


@product_login_required
@require_POST
def retry(request, case_id, chat_id, turn_id):
    case = get_case(request.user, case_id, edit=True)
    turn = _get_turn(case, chat_id, turn_id)
    route = _route_context(case, request.user, turn=turn)
    try:
        if (
            not route["route_token"]
            or request.POST.get("route") != route["route_token"]
        ):
            raise ValidationError(
                "Review the current processing destination before retrying."
            )
        turn = services.retry_turn(
            request.user,
            case.pk,
            chat_id,
            turn_id,
            expected_route=route["selected_route"],
        )
    except (AnalysisError, ValidationError) as exc:
        messages.error(
            request,
            error_message(exc.code)
            if isinstance(exc, AnalysisError)
            else " ".join(exc.messages),
        )
    return redirect("core:chat:reply", case.pk, chat_id, turn.pk)


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
def proposal(request, case_id, chat_id, turn_id):
    from core.models import ChatAnalysisProposal

    from . import proposals

    case = get_case(request.user, case_id, edit=True)
    turn = _get_turn(case, chat_id, turn_id)
    check = get_object_or_404(
        ChatAnalysisProposal.objects.select_related("document", "parent__chat"),
        parent=turn,
        document__case=case,
    )
    reply_url = reverse("core:chat:reply", args=(case.pk, chat_id, turn.pk))
    if check.status != "offered":
        return redirect(reply_url)
    unavailable = ""
    if request.method == "POST":
        try:
            proposals.respond(
                request.user,
                case_id,
                chat_id,
                turn_id,
                request.POST.get("action"),
                request.POST.get("confirmation", ""),
            )
        except (AnalysisError, ValidationError) as error:
            unavailable = (
                error_message(error.code)
                if isinstance(error, AnalysisError)
                else " ".join(error.messages)
            )
        else:
            return redirect(reply_url)
    if not unavailable:
        try:
            proposals.check_offer(check)
        except AnalysisError as error:
            unavailable = error_message(error.code)
    return render(
        request,
        "core/evidence_chat/proposal.html",
        case_context(case, request.user)
        | {
            "thread": turn.chat,
            "turn": turn,
            "proposal": check,
            "reply_url": reply_url,
            "unavailable": unavailable,
            "confirmation": proposals.reviewed_token(check, request.user),
            "external_destination": execution_destination(turn.execution)
            if turn.execution["location"] == "external"
            else "",
        },
        status=409 if unavailable and request.method == "POST" else 200,
    )


@product_login_required
@require_POST
def update_answer(request, case_id, chat_id, turn_id):
    case = get_case(request.user, case_id, edit=True)
    parent = _get_turn(case, chat_id, turn_id)
    route = _route_context(case, request.user, turn=parent)
    try:
        if (
            not route["route_token"]
            or request.POST.get("route") != route["route_token"]
        ):
            raise ValidationError("Review the current processing destination.")
        turn = services.submit_turn(
            request.user,
            case.pk,
            parent.question,
            submission_id=request.POST.get("submission_id"),
            chat_id=chat_id,
            expected_route=route["selected_route"],
            update_of=parent.pk,
            selected_evidence=parent.plan.get("selected_evidence"),
        )
    except (AnalysisError, ValidationError) as exc:
        messages.error(
            request,
            error_message(exc.code)
            if isinstance(exc, AnalysisError)
            else " ".join(exc.messages),
        )
        return redirect("core:chat:reply", case.pk, chat_id, turn_id)
    return redirect("core:chat:reply", case.pk, chat_id, turn.pk)
