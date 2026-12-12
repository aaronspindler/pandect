"""Bounded chat previews and outstanding failures on Processing."""

from django.db.models import Exists, OuterRef

from core.analysis.navigation import ProcessingPage
from core.analysis.processing_sections import (
    COMPLETED_PREVIEW_LIMIT,
    NEEDS_ATTENTION_LIMIT,
    WorkSection,
    failure_preview,
    status_counts,
)
from core.models import ChatTurn


def later_chat_turns(case):
    return ChatTurn.objects.filter(
        case=case, chat_id=OuterRef("chat_id"), ordinal__gt=OuterRef("ordinal")
    )


def chat_work(case, history_page, completed_only):
    chat_turns = (
        ChatTurn.objects.filter(case=case, chat__case=case)
        .order_by("-created_at")
        .only("id", "chat_id", "question", "status", "total", "reviewed", "mode")
    )
    chat_counts = status_counts(chat_turns)
    failed_chat = chat_turns.filter(status="failed")
    current_chat_failures = (
        failure_preview(failed_chat.filter(~Exists(later_chat_turns(case))))
        if chat_counts.get("failed")
        else []
    )
    return WorkSection(
        chat_turns,
        chat_counts,
        current_chat_failures,
        {
            "completed_chat": chat_turns.filter(status="complete")[
                :COMPLETED_PREVIEW_LIMIT
            ],
            "failed_chat": current_chat_failures[:NEEDS_ATTENTION_LIMIT],
            "more_failed_chat": len(current_chat_failures) > NEEDS_ATTENTION_LIMIT,
            "chat_failure_history": history_page(
                failed_chat, ProcessingPage.CHAT_FAILURES
            )
            if not completed_only and chat_counts.get("failed")
            else (),
        },
    )
