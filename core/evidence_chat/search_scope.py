"""Apply unambiguous investigator-specified type and date filters on every pass."""

import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from core.case_search.sources import LABELS
from core.evidence.source_clocks import is_date_only_message
from core.evidence.types import KINDS
from core.models import ChatTurn

WORD_CHAR = re.compile(r"\w")
SCOPE_TOKEN = re.compile(r"(?:^|[\s(\[:])(type|from|through|on):(\S*)", re.I)
REVIEW_TYPES = (*KINDS, "finding")
FIELDS = {"passage": "extraction", "finding": "finding"}
REQUEST_PREFIX = r"^\s*(?:(?:please|can you|could you)\s+)?"
ENUMERATED = re.compile(
    REQUEST_PREFIX
    + r"(?P<after>after\s+)?(?:check|review|search|inspect)(?P<gerund>ing)?\s+"
    r"(?:all(?:\s+the)?|every|each)\s+"
    r"(?P<population>records?|sources?|(?:text\s+)?messages?|items?)\b",
    re.I,
)
FULL_REVIEW = re.compile(
    REQUEST_PREFIX + r"(?:(?:do|run|start|perform)\s+)?(?:a\s+)?(?:full|exhaustive)\s+"
    r"(?:review|search)\b"
    r"(?:\s+(?:of|through|across)\s+(?:(?:all(?:\s+the)?|every|each|the)\s+)?"
    r"(?:(?P<messages>(?:text\s+)?messages?)|case|evidence|records?|sources?)\b)?",
    re.I,
)
FULL_REVIEW_VERSION = 4
REVIEW_INTENT_REQUIRED = "chat_review_intent_required"


def _quotations(question):
    """Locate complete quotations without confusing apostrophes for quotes."""
    closers = {"“": "”", "‘": "’", '"': '"', "'": "'"}
    start = 0
    for index, quote in enumerate(question):
        if index < start or quote not in closers:
            continue
        end = question.find(closers[quote], index + 1)
        if end == -1:
            # No later opener of this kind can close. Scan that suffix only once.
            del closers[quote]
            continue
        if quote == "'" and (
            (index > 0 and WORD_CHAR.match(question, index - 1))
            or WORD_CHAR.match(question, end + 1)
        ):
            continue
        start = end + 1
        yield index, start


def _unquoted(question):
    """Mask complete quotations at their original offsets."""
    text = list(question)
    for start, end in _quotations(question):
        text[start:end] = " " * (end - start)
    return "".join(text)


def review_population(question, *, explicit=False):
    """Identify the population the investigator explicitly asked chat to review."""
    if explicit:
        # An exact command or a labeled prefix names the population. A loose
        # prefix can describe a smaller set, e.g. all records in one excerpt.
        question = question.partition(":")[0].strip().rstrip(".!? ")
    else:
        question = _unquoted(question)
    enumerated = ENUMERATED.fullmatch if explicit else ENUMERATED.match
    full = FULL_REVIEW.fullmatch if explicit else FULL_REVIEW.match
    if match := enumerated(question):
        if explicit and (
            match["after"]
            or match["gerund"]
            or match["population"].lower() in {"item", "items"}
        ):
            return ""
        return "text-message" if "message" in match["population"].lower() else "all"
    if match := full(question):
        return "text-message" if match["messages"] else "all"
    return ""


def review_prompt(question):
    """Separate an explicit population label from the investigator's request."""
    population = review_population(question, explicit=True)
    if population and ":" in question:
        return population, question.partition(":")[2].strip() or question
    return population, question


def _scope(question, timezone_name):
    """Parse only explicit, unquoted filters. Never apply a partial scope."""
    selected = {}
    start = end = None
    for field, value in SCOPE_TOKEN.findall(_unquoted(question)):
        field = field.lower()
        value = value.rstrip(".?!,)]").lower()
        if field == "type":
            if value not in LABELS or selected.get("record_type", value) != value:
                return {}, "Which record type should I review? Check the type: filter."
            selected["record_type"] = value
            continue
        try:
            day = date.fromisoformat(value)
            if day.isoformat() != value:
                raise ValueError
        except ValueError:
            return {}, "Which calendar date should I use? Enter it as YYYY-MM-DD."
        if field in ("from", "on"):
            if start and start != day:
                return {}, "Which start date should I use?"
            start = day
        if field in ("through", "on"):
            if end and end != day:
                return {}, "Which end date should I use?"
            end = day
    if start and end and start > end:
        return {}, "Choose a date range with the start on or before the end."
    if start:
        selected["start"] = datetime.combine(start, time.min, ZoneInfo(timezone_name))
    if end and end < date.max:
        selected["end"] = datetime.combine(
            end + timedelta(days=1), time.min, ZoneInfo(timezone_name)
        )
    return selected, ""


def review_filter_problem(question):
    return _scope(question, "UTC")[1]


def search_filters(question, timezone_name):
    return _scope(question, timezone_name)[0]


def without_filters(question):
    """Keep quoted terms intact when separating validated scope tokens."""
    prompt = list(question)
    for token in SCOPE_TOKEN.finditer(_unquoted(question)):
        start, end = token.span()
        prompt[start:end] = " " * (end - start)
    return "".join(prompt).strip()


def search_term(query):
    """Prefer a quoted phrase to a literal search for an entire question."""
    prompt = without_filters(query)
    spans = list(_quotations(prompt))
    if len(spans) == 1:
        start, end = spans[0]
        return prompt[start + 1 : end - 1].strip()
    return prompt


def question_filters(turn):
    scope = search_filters(turn.question, turn.plan.get("timezone", "UTC"))
    if kind := turn.plan.get("exact_count", {}).get("record_type"):
        scope["record_type"] = kind
    return scope


def preceding_review_clarification(turn):
    from . import engine

    if (
        turn.ordinal <= 1
        or engine.NEW_QUESTION.match(turn.question)
        or turn.question.rstrip().endswith("?")
        or engine.review_requested(turn.question)
    ):
        return None
    previous = (
        ChatTurn.objects.filter(
            case_id=turn.case_id,
            chat_id=turn.chat_id,
            ordinal=turn.ordinal - 1,
            status="complete",
            mode="clarification",
        )
        .only("question", "answer", "plan")
        .first()
    )
    if previous and engine.review_requested(previous.question):
        return previous
    return None


def review_restart_code(turn):
    if "selected_evidence" in turn.plan:
        selection = turn.plan["selected_evidence"]
        if (
            not isinstance(selection, dict)
            or selection.get("version") != 1
            or turn.mode != "full"
            or turn.plan.get("review_version") != FULL_REVIEW_VERSION
            or turn.plan.get("review_kind") != "interpretive"
            or turn.plan.get("filters") != {}
            or any(
                key in turn.plan
                for key in (
                    "manifest",
                    "literal",
                    "exact_count",
                    "count_revision",
                    "approved_proposal",
                    "graph_checks",
                    "history_digest",
                    "saved_extraction",
                    "recorded_selection",
                )
            )
            or turn.status != "complete"
            and (
                turn.plan.get("stage") not in ("review", "verify")
                or turn.plan.get("question") != turn.question
            )
        ):
            return "chat_review_scope_retired"
        return ""
    if turn.error_code in {"chat_review_scope_retired", REVIEW_INTENT_REQUIRED}:
        return turn.error_code
    if (
        turn.status != "complete"
        and turn.plan.get("stage", "start") != "start"
        and review_filter_problem(turn.question)
    ):
        return "chat_review_scope_retired"
    if turn.mode != "full":
        return ""
    version = turn.plan.get("review_version")
    intent = (
        REVIEW_INTENT_REQUIRED
        if turn.status != "complete"
        and turn.plan.get("explicit_population_review") is not True
        else ""
    )
    if version == FULL_REVIEW_VERSION:
        return intent
    if version == 3:
        if turn.status == "complete":
            return ""
        if turn.plan.get("literal"):
            return "chat_literal_review_retired"
        # Old labeled counts and literal searches could run as model reviews.
        from .engine_counts import LITERAL_QUERY, QUERY

        population, prompt = review_prompt(turn.question)
        if population and (
            LITERAL_QUERY.fullmatch(prompt) or QUERY.fullmatch(" ".join(prompt.split()))
        ):
            return "chat_review_scope_retired"
        return intent
    if version == 2:
        # Keep published replies inspectable. An interrupted scan must not
        # combine prior matches with the new scope or literal rules.
        if turn.status == "complete":
            return ""
        if turn.plan.get("literal"):
            return "chat_literal_review_retired"
        counts = turn.plan.get("filters", {})
        if question_filters(turn) or (
            "day" in counts and "text-message" in counts.get("kinds", ())
        ):
            return "chat_review_scope_retired"
        return intent
    if review_population(turn.question) == "text-message":
        if version != 1 or question_filters(turn).get("record_type") != "text-message":
            return "chat_review_scope_retired"
    previous = preceding_review_clarification(turn)
    if previous and review_population(previous.question) == "text-message":
        if (
            version != 1
            or turn.plan.get("scoped_clarification") != str(previous.pk)
            or question_filters(previous).get("record_type") != "text-message"
            or question_filters(turn).get("record_type", "text-message")
            != "text-message"
        ):
            return "chat_review_scope_retired"
    if version == 1:
        return intent
    if question_filters(turn):
        return "chat_review_scope_retired"
    if turn.plan.get("literal"):
        return "chat_literal_review_retired"
    return intent


def dated_originals(case, kind, filters):
    from core.case_search.sources import dated, sources

    start, end = filters.get("start"), filters.get("end")
    matches = dated(sources(case, kind), start, end)
    if kind == "text-message" and (start or end):
        matches = matches.filter(~is_date_only_message(case))
    return matches


def scope_rows(queryset, case, surface, kind, filters, *, include_recordings=False):
    if not filters:
        return queryset
    from core.case_search.scoped_sources import source_queryset

    if surface in ("original", "attachment"):
        if filters.get("record_type", kind) != kind:
            return queryset.none()
        matches = dated_originals(case, kind, filters).order_by().values("pk")
        if surface == "original":
            return queryset.filter(pk__in=matches)
        parent = "phone_call" if kind == "phone-call" else "facetime"
        queryset = queryset.filter(**{f"{parent}__in": matches})
        return queryset if include_recordings else queryset.exclude(transcript="")
    matches = source_queryset(case, FIELDS[surface], **filters).order_by().values("pk")
    return queryset.filter(pk__in=matches)


def dependencies_in_scope(case, locator, filters):
    """Require derived context to respect the scope of its contributing originals."""
    surface = locator["surface"]
    if surface not in ("finding", "passage"):
        return True
    dates = {key: filters[key] for key in ("start", "end") if filters.get(key)}
    record_type = filters.get("record_type") if surface == "passage" else None
    if not (dates or record_type):
        return True
    inputs = defaultdict(set)
    for dep in locator["dependencies"]:
        kind = dep["kind"]
        if kind not in KINDS or record_type and kind != record_type:
            return False
        inputs[kind].add(dep["id"])
    return bool(inputs) and all(
        dated_originals(case, kind, dates).filter(pk__in=ids).count() == len(ids)
        for kind, ids in inputs.items()
    )


def context_source_allowed(case, locator, filters):
    """Check the active turn's scope before a locator can supply model context."""
    surface = locator["surface"]
    if not filters:
        return True

    from . import corpus

    kind = locator["kind"] if surface in ("original", "attachment") else ""
    if (surface, kind) not in corpus.surfaces():
        # Apply the same source-specific dates and type as case search.
        # A saved locator alone cannot establish membership in the scope.
        from core.case_search import material

        source = SimpleNamespace(
            surface=locator.get("record_surface", surface),
            kind=locator["kind"],
            source_key=locator["pk"],
        )
        if (source.surface, source.kind) not in material.surfaces() and (
            source.surface,
            "",
        ) not in material.surfaces():
            return False
        found = material.read(case, source, filters=filters, chat_scope=True)
        return bool(found and found.locator["key"] == locator["key"])
    rows = corpus.rows(case, surface, kind, False, retained=True)
    return dependencies_in_scope(case, locator, filters) and (
        scope_rows(rows, case, surface, kind, filters, include_recordings=True)
        .filter(pk=locator["pk"])
        .exists()
    )
