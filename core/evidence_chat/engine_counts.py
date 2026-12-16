"""Count explicit structured record filters using reported case data."""

import re
from datetime import date
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from core.case_search.sources import name
from core.evidence.queries import local_date_range, scoped_evidence
from core.evidence.source_clocks import (
    is_date_only_message,
    message_event_clock,
    timestamp_fields,
)
from core.evidence.types import CALL_KINDS, COMMUNICATION_KINDS, LOCATION_KINDS
from people.models import Person
from phone.conversations import reported_pair

KINDS = {
    "text messages": ["text-message"],
    "messages": ["text-message"],
    "texts": ["text-message"],
    "phone calls": ["phone-call"],
    "facetime calls": ["facetime"],
    "calls": list(CALL_KINDS),
    "communications": list(COMMUNICATION_KINDS),
    "observations": list(LOCATION_KINDS),
    "recorded events": [*COMMUNICATION_KINDS, *LOCATION_KINDS],
    "images": ["image"],
    "photos": ["image"],
    "documents": ["document"],
    "recordings": ["audio"],
    "audio recordings": ["audio"],
    "vehicle locations": ["vehicle-location"],
    "person locations": ["person-location"],
    "location records": ["location"],
    "text records": ["text"],
}
QUERY = re.compile(
    r"(?:how many|(?:what is |what's )?(?:the )?(?:total )?(?:number|count) of"
    r"|count(?: all)?|(?:show|list|find) (?:me )?(?:all|every)) "
    r"(?P<kind>" + "|".join(KINDS) + r")"
    r"(?: (?:are (?:there|recorded)|do we have"
    r"|were (?P<verb>recorded|sent|exchanged)))?"
    r"(?: (?:in|for|across) (?:the|this|my) case)?"
    r"(?: between (?P<first>[^?.,]+?) and (?P<second>[^?.,]+?))?"
    r"(?: on (?P<day>\d{4}-\d{2}-\d{2}|monday|tuesday|wednesday|thursday"
    r"|friday|saturday|sunday))?"
    r"[?.!]*",
    re.I,
)
DAYS = set("monday tuesday wednesday thursday friday saturday sunday".split())

# Whole-question matching keeps qualifications, negation and unquoted concepts
# on the interpretive route. A literal always fits inside the review overlap.
LITERAL_QUERY = re.compile(
    r"(?:please\s+)?(?:list|find|show|identify)\s+(?:me\s+)?(?:every|all(?:\s+the)?)\s+"
    r"(?P<active>active\s+)?records?\s+(?:that\s+|which\s+)?(?:mention|contain)(?:s|ing)?\s+"
    r'(?:"(?P<quoted>[^"\r\n]{1,80})"|“(?P<curly>[^”\r\n]{1,80})”|'
    r"'(?P<single>[^'\r\n]{1,80})'|‘(?P<curly_single>[^’\r\n]{1,80})’|"
    r"(?P<name>[^\W\d_][\w’'-]{0,79})\s+by\s+name)[.!?]?",
    re.I,
)


# Infer only literal wording and record kinds the case search can reproduce.
# A participant, date or semantic condition must never silently disappear.
COUNT_TYPES = {
    "texts": "text-message",
    "messages": "text-message",
    "text messages": "text-message",
    "text records": "text",
    "documents": "document",
    "findings": "finding",
    "notes": "note",
    "reports": "report",
    "records": "",
}
POPULATION = "(?P<kind>" + "|".join(COUNT_TYPES) + ")"
COUNT_PREFIX = r"(?:how many|count(?: all)?|(?:what is the )?(?:count|number) of)\s+"
MENTION_COUNT = re.compile(
    COUNT_PREFIX
    + POPULATION
    + r"\s+(?:(?:that|which)\s+)?(?:mention(?:ing|ed)?|contain(?:ing|ed)?"
    r"|include(?:d)?|including|with)\s+(?P<term>.+)",
    re.I,
)
FREQUENCY_COUNT = re.compile(
    r"(?:(?:how often|how many times)\s+(?:is|was|does|did)\s+(?P<subject>.+?)\s+"
    r"(?:appear|occur|come up|mentioned|used|written|found)"
    r"|" + COUNT_PREFIX + r"(?:occurrences|mentions|instances)\s+of\s+(?P<term>.+?)"
    r"(?:\s+are there)?)"
    r"(?:\s+(?:in|across)\s+(?:the\s+)?" + POPULATION + r")?",
    re.I,
)
QUALIFIERS = re.compile(
    r"""\s(?:or|and|but|except|without|before|after|between|from|on|since|by|during|in|last|yesterday|today|excluding|sent|received)\b|["“”\r\n]""",
    re.I,
)


def count_terms(question):
    """Extract a literal and source type. An empty literal needs clarification."""
    from .search_scope import (
        REQUEST_PREFIX,
        review_prompt,
        search_filters,
        without_filters,
    )

    population, question = review_prompt(question)
    prompt = re.sub(REQUEST_PREFIX, "", without_filters(question), flags=re.I)
    prompt = prompt.rstrip(".?! ")
    match = MENTION_COUNT.fullmatch(prompt) or FREQUENCY_COUNT.fullmatch(prompt)
    if not match:
        return None
    term = (match["term"] or match["subject"]).strip()
    term = re.sub(
        r"^(?:(?:the|a|an)\s+)?(?:(?:word|phrase|term)\s+)?", "", term, flags=re.I
    )
    if term[:1] in ('"', "'", "“", "‘"):
        closer = {"“": "”", "‘": "’"}.get(term[0], term[0])
        term = term[1:-1] if term.endswith(closer) and closer not in term[1:-1] else ""
    elif QUALIFIERS.search(term):
        term = ""
    if not term.strip() or len(term) > 200:
        term = ""
    kind = COUNT_TYPES[(match["kind"] or "records").lower()]
    if not kind:
        kind = search_filters(question, "UTC").get("record_type", "")
    if not kind and population == "text-message":
        kind = population
    return term, kind


def count_summary(count):
    """Only local, verified search totals are eligible for publication."""
    if "records" not in count:
        return "Exact search was unavailable. No count could be verified."
    records = count["records"]
    occurrences = count["occurrences"]
    unit = "message" if count["body_only"] else "record"
    text = (
        f"{records:,} matching {unit}{'' if records == 1 else 's'}"
        f" · {occurrences:,} occurrence{'' if occurrences == 1 else 's'}"
    )
    if not count["complete"]:
        text += " in available text only. Coverage is incomplete."
    return text


def literal_question(question, *, include_archived):
    match = LITERAL_QUERY.fullmatch(question.strip())
    if match and not (include_archived and match["active"]):
        literal = (
            match["quoted"]
            or match["curly"]
            or match["single"]
            or match["curly_single"]
            or match["name"]
        )
        return literal if literal.strip() else ""
    return ""


def _people(case, value):
    value = value.strip().strip('"“”')
    return list(
        Person.objects.filter(case=case)
        .alias(label=name())
        .filter(
            Q(label__iexact=value)
            | Q(email__iexact=value)
            | Q(phone_number__iexact=value)
            | Q(first_name__iexact=value)
            | Q(last_name__iexact=value)
        )
        .values_list("pk", flat=True)[:2]
    )


def structured_question(turn, question):
    """Return an executable filter or a focused clarification for ambiguous fields."""
    match = QUERY.fullmatch(" ".join(question.split()))
    if not match:
        return None, ""
    kinds = KINDS[match["kind"].lower()]
    if (match["verb"] or "").lower() in ("sent", "exchanged") and kinds != [
        "text-message"
    ]:
        return None, ""
    filters = {"kinds": kinds}
    if match["first"]:
        if not set(kinds) <= set(COMMUNICATION_KINDS):
            return None, ""
        parties = []
        for key in ("first", "second"):
            ids = _people(turn.case, match[key])
            if not ids:
                # A phrase beyond the recognized grammar (e.g. 'and B about X')
                # belongs in a content review; never silently discard its condition.
                return None, ""
            if len(ids) > 1:
                return (
                    None,
                    f"Which person do you mean by “{match[key]}”? "
                    "Give their full recorded name or identifier.",
                )
            parties.append(str(ids[0]))
        filters["parties"] = parties
    if match["day"]:
        day = match["day"].lower()
        if day in DAYS:
            return None, f"Which calendar date do you mean by {day.title()}?"
        try:
            filters["day"] = date.fromisoformat(day).isoformat()
        except ValueError:
            return None, "Which valid calendar date should I use?"
        filters["timezone"] = (
            turn.plan.get("timezone") or turn.asked_by.timezone or "UTC"
        )
    return filters, ""


def is_filtered_count(question, filters):
    return bool(
        ("parties" in filters or "day" in filters)
        and not question.lstrip().casefold().startswith(("list ", "show ", "find "))
    )


def count_clock(kind):
    """Use the primary recorded clock, including when its value is missing."""
    field, _ = next(timestamp_fields(kind, "all"))
    return field


def count_candidates(rows, case, kind, filters, *, through=None):
    """Freeze only eligible matches and unknown dates for a scoped count."""
    if parties := filters.get("parties"):
        rows = rows.filter(reported_pair(*parties))
    if "day" in filters:
        clock = count_clock(kind)
        day = date.fromisoformat(filters["day"])
        zone = ZoneInfo(filters["timezone"])
        bounds = local_date_range(clock, start=day, end=day, zone=zone)
        unknown = Q(**{clock + "__isnull": True})
        if kind == "text-message":
            unknown |= Q(is_date_only_message(case, through=through))
        rows = rows.filter(bounds | unknown)
    return rows


def evaluate(case, sources, filters, *, through=None):
    """Classify each frozen original, using case-enforced participant relationships."""
    result = {}
    for kind in filters["kinds"]:
        ids = [source.evidence_id for source in sources if source.evidence_kind == kind]
        if not ids:
            continue
        qs = scoped_evidence(case, kind).filter(pk__in=ids)
        if "parties" in filters:
            qs = qs.filter(reported_pair(*filters["parties"]))
        if "day" not in filters:
            result.update((pk, "match") for pk in qs.values_list("pk", flat=True))
            continue
        clock = (
            message_event_clock(case, through=through)
            if kind == "text-message"
            else count_clock(kind)
        )
        zone = ZoneInfo(filters["timezone"])
        day = date.fromisoformat(filters["day"])
        for pk, timestamp in qs.values_list("pk", clock):
            if timestamp is None:
                result[pk] = "uncertain"
            elif timezone.localdate(timestamp, zone) == day:
                result[pk] = "match"
    return result
