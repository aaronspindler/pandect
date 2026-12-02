"""Select bounded, case-scoped originals for one message-lead check."""

import re
from datetime import UTC, date, datetime, timedelta

from django.conf import settings
from django.db.models import F, Q, Value
from django.db.models.functions import Abs, Extract, Length, Substr

from core.evidence.queries import scoped_evidence
from core.evidence.source_clocks import (
    is_date_only_message,
    message_event_time,
    reported_message_day,
)
from phone.analysis.message_leads import MAX_CHARACTERS, MAX_SOURCES
from phone.session_matching import REPLY_WINDOW, message_context

REFERENCE_DAYS = 31
REFERENCE_LIMIT = 12
REFERENCE_CANDIDATE_LIMIT = 128
PERIOD_CUE_LIMIT = 8
NEARBY_LIMIT = 10
CONTEXT_LIMIT = 6
RELATIVE_DAYS = {"yesterday": -1, "today": 0, "tonight": 0, "tomorrow": 1}
WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
PERIOD = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|today|yesterday|tomorrow|tonight|"
    + "|".join(WEEKDAYS)
    + r"|noon|midnight|\d{1,2}:\d{2}|\d{1,2}\s?[ap]m|"
    r"at[ \t]{1,4}(?:one|two|three|four|five|six|seven|eight|nine|"
    r"ten|eleven|twelve))\b",
    re.I,
)


def _range(moment, delta):
    lower = datetime.min.replace(tzinfo=UTC)
    upper = datetime.max.replace(tzinfo=UTC)
    return max(moment, lower + delta) - delta, min(moment, upper - delta) + delta


def _calendar_day(day, offset):
    ordinal = max(1, min(date.max.toordinal(), day.toordinal() + offset))
    return date.fromordinal(ordinal)


def _period_cues(message, text):
    """Literal wording and candidate calendar dates are retrieval cues only."""
    terms = list(dict.fromkeys(PERIOD.findall(text.lower())))
    time = message_event_time(message)
    anchor_day = reported_message_day(message) or (time.date() if time else None)
    days = set()
    for term in terms[:PERIOD_CUE_LIMIT]:
        if term[:1].isdigit() and "-" in term:
            try:
                days.add(date.fromisoformat(term))
            except ValueError:
                continue
        elif anchor_day and term in WEEKDAYS:
            delta = (anchor_day.weekday() - WEEKDAYS.index(term)) % 7
            days.add(_calendar_day(anchor_day, -delta))
            days.add(_calendar_day(anchor_day, 7 - delta))
        elif anchor_day and term in RELATIVE_DAYS:
            days.add(_calendar_day(anchor_day, RELATIVE_DAYS[term]))

    return set(terms[:PERIOD_CUE_LIMIT]), anchor_day, days, len(terms)


def select_message_lead_sources(case, message):
    """The later retained original owns the comparison, regardless of send order."""
    if message.case_id != case.pk or message.is_archived:
        raise ValueError("The focus message must be active and belong to the case.")
    choices = [{"kind": "text-message", "id": str(message.pk)}]
    remaining = MAX_CHARACTERS - len(message.body)
    source_limit = min(settings.PANDECT_ANALYSIS_MAX_SOURCES, MAX_SOURCES)
    seen = {message.pk}
    coverage = {
        "reference_window_days": REFERENCE_DAYS,
        "nearby_window_hours": int(REPLY_WINDOW.total_seconds() / 3600),
        "source_limit": source_limit,
        "character_limit": MAX_CHARACTERS,
        "limited": False,
    }
    params = {"focus_message": str(message.pk), "lead_coverage": coverage}
    if remaining <= 0 or not message.body.strip():
        coverage["limited"] = True
        return choices, params

    active = (
        scoped_evidence(case, "text-message")
        .filter(is_archived=False, image_source_anchor__isnull=True)
        .exclude(pk=message.pk)
    )
    moment = message_event_time(message)

    def add_candidates(rows, limit, label):
        nonlocal remaining
        coverage[label] = 0
        coverage["limited"] |= len(rows) > limit
        for pk, length in rows[:limit]:
            if length > remaining or len(choices) >= source_limit:
                coverage["limited"] = True
                continue
            choices.append({"kind": "text-message", "id": str(pk)})
            remaining -= length
            seen.add(pk)
            coverage[label] += 1

    def collect(queryset, limit, label, *order):
        rows = list(
            queryset.exclude(pk__in=seen)
            .annotate(body_length=Length("body"))
            .order_by(*order)
            .values_list("pk", "body_length")[: limit + 1]
        )
        add_candidates(rows, limit, label)

    if message.group_source_id:
        conversation = active.filter(group_source_id=message.group_source_id)
    else:
        conversation = active.filter(
            Q(sender_id=message.sender_id, recipient_id=message.recipient_id)
            | Q(sender_id=message.recipient_id, recipient_id=message.sender_id)
        )
    if moment:
        distance = Abs(Extract(F("occurred_at") - Value(moment), "epoch"))
        collect(
            conversation.filter(occurred_at__range=_range(moment, REPLY_WINDOW)).filter(
                ~is_date_only_message(case)
            ),
            CONTEXT_LIMIT,
            "context_messages",
            distance,
            "pk",
        )
    elif (context := message_context(message)) and context.case_id == case.pk:
        # Source order can supply context even when a message has no reported time.
        collect(
            conversation.filter(
                communication_context__source_document_id=context.source_document_id,
                communication_context__source_row__range=(
                    max(1, context.source_row - CONTEXT_LIMIT),
                    context.source_row + CONTEXT_LIMIT,
                ),
            ),
            CONTEXT_LIMIT,
            "context_messages",
            Abs(F("communication_context__source_row") - context.source_row),
            "pk",
        )
    if message.recipient_id is None:
        return choices, params

    peers = active.filter(
        Q(created_at__lt=message.created_at)
        | Q(created_at=message.created_at, pk__lt=message.pk),
        sender_id=message.sender_id,
        recipient__isnull=False,
    ).exclude(recipient_id=message.recipient_id)
    if moment:
        collect(
            peers.filter(occurred_at__range=_range(moment, REPLY_WINDOW)).filter(
                ~is_date_only_message(case)
            ),
            NEARBY_LIMIT,
            "nearby_comparisons",
            distance,
            "pk",
        )
    span = timedelta(days=REFERENCE_DAYS)
    if message.occurred_at:
        period = Q(occurred_at__range=_range(message.occurred_at, span))
        period |= Q(
            occurred_at__isnull=True, created_at__range=_range(message.created_at, span)
        )
    else:
        period = Q(created_at__range=_range(message.created_at, span))
    terms, day, days, term_count = _period_cues(message, message.body)
    coverage["explicit_period_cues"] = min(term_count, PERIOD_CUE_LIMIT)
    coverage["limited"] |= term_count > PERIOD_CUE_LIMIT
    # Bound the candidate population before touching any bodies. The retained
    # order has a case index and is stable even for untimed or late imports.
    candidate_ids = list(
        peers.filter(period)
        .exclude(pk__in=seen)
        .order_by("-created_at", "-pk")
        .values_list("pk", flat=True)[: REFERENCE_CANDIDATE_LIMIT + 1]
    )
    coverage["limited"] |= len(candidate_ids) > REFERENCE_CANDIDATE_LIMIT
    candidates = (
        active.filter(pk__in=candidate_ids[:REFERENCE_CANDIDATE_LIMIT])
        .select_related("communication_context__source_document")
        .only(
            "case_id",
            "occurred_at",
            "communication_context__case_id",
            "communication_context__message_id",
            "communication_context__source_sha256",
            "communication_context__raw_timestamp",
            "communication_context__source_document",
            "communication_context__source_document__case_id",
            "communication_context__source_document__is_archived",
            "communication_context__source_document__sha256",
        )
        .annotate(
            lead_text=Substr("body", 1, MAX_CHARACTERS), body_length=Length("body")
        )
        .order_by("-created_at", "-pk")
    )
    matching, sent_on_day = [], []
    for candidate in candidates:
        if not candidate.lead_text.strip():
            continue
        candidate_terms, candidate_day, candidate_days, count = _period_cues(
            candidate, candidate.lead_text
        )
        coverage["limited"] |= count > PERIOD_CUE_LIMIT
        row = (candidate.pk, candidate.body_length)
        if (
            (terms & candidate_terms).difference(RELATIVE_DAYS)
            or day in candidate_days
            or days & candidate_days
        ):
            matching.append(row)
        elif candidate_day in days:
            sent_on_day.append(row)
    add_candidates(matching + sent_on_day, REFERENCE_LIMIT, "period_comparisons")
    return choices, params
