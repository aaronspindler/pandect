"""Bounded chat previews and outstanding failures on Processing."""

from django.db.models import Exists, OuterRef, Q

from core.analysis.navigation import ProcessingPage
from core.analysis.processing_sections import (
    COMPLETED_PREVIEW_LIMIT,
    NEEDS_ATTENTION_LIMIT,
    WorkSection,
    active_by_status,
    failure_preview,
    status_counts,
)
from core.models import ChatTurn


def case_turns(case):
    return ChatTurn.objects.filter(case=case, chat__case=case)


def current_chat_failure(case):
    later = ChatTurn.objects.filter(
        case=case, chat_id=OuterRef("chat_id"), ordinal__gt=OuterRef("ordinal")
    )
    return Q(status="failed") & ~Exists(later)


def chat_work(case, history_page, completed_only):
    chat_turns = (
        case_turns(case)
        .order_by("-created_at")
        .only("id", "chat_id", "question", "status", "total", "reviewed", "mode")
    )
    chat_counts = status_counts(chat_turns)
    failed_chat = chat_turns.filter(status="failed")
    current_chat_failures, failure_count = (
        failure_preview(chat_turns.filter(current_chat_failure(case)))
        if chat_counts.get("failed")
        else ([], 0)
    )
    return WorkSection(
        active_by_status(chat_turns),
        chat_counts,
        failure_count,
        {
            "completed_chat": chat_turns.filter(status="complete")[
                :COMPLETED_PREVIEW_LIMIT
            ],
            "failed_chat": current_chat_failures,
            "more_failed_chat": failure_count > NEEDS_ATTENTION_LIMIT,
            "chat_failure_history": history_page(
                failed_chat, ProcessingPage.CHAT_FAILURES
            )
            if not completed_only and chat_counts.get("failed")
            else (),
        },
    )
