"""Source bounds and token rules shared by text and communication analysis."""

import re
from itertools import islice

from django.core.exceptions import ValidationError

from core.evidence.source_clocks import message_event_time, reported_message_day

MAX_SOURCES = 500
MAX_TEXT_CHARS = 1_000_000
WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?", re.UNICODE)
FUNCTION_WORDS = set(
    (
        "a an the and or but if while because as of at by for "
        "from in into on to with without i me my mine we us our"
        " you your he him his she her it its they them their "
        "this that these those is are was were be been am do "
        "does did have has had not no so than then"
    ).split()
)
STOPWORDS = FUNCTION_WORDS | set(
    "will would can could should may might also just very".split()
)


def reported_record_clock(source):
    """Return an explicit instant or a source calendar date, never a guessed time."""
    if source.kind == "text-message":
        instant = message_event_time(source.item)
        if not instant:
            day = reported_message_day(source.item)
            return None, day.isoformat() if day else None
    else:
        instant = getattr(source.item, "occurred_at", None)
    return instant.isoformat() if instant else None, None


def spread_indices(total, count):
    """Choose count positions in order, using the lower middle for one."""
    if count == 1:
        return [(total - 1) // 2]
    return [index * (total - 1) // (count - 1) for index in range(count)]


def phrase_spans(text, ranges):
    """Yield case-folded three-word phrases and exact contiguous source spans."""
    for start, end in ranges:
        words = []
        for word in WORD.finditer(text, start, end):
            words.append(word)
            if len(words) == 3:
                yield (
                    " ".join(match.group().casefold() for match in words),
                    words[0].start(),
                    words[-1].end(),
                )
                del words[0]


def phrase_examples(source, text, ranges, terms, limit):
    if not terms:
        return []
    return list(
        islice(
            (
                source.anchor(start=start, end=end)
                for term, start, end in phrase_spans(text, ranges)
                if term in terms
            ),
            limit,
        )
    )


def bounded_sources(sources):
    sources = list(sources)
    if len(sources) > MAX_SOURCES:
        raise ValidationError("Select at most 500 sources.")
    if len({str(s.id) for s in sources}) != len(sources):
        raise ValidationError("Each input source must be selected once.")
    if sum(len(s.text) for s in sources) > MAX_TEXT_CHARS:
        raise ValidationError(
            "Selected text exceeds the one-million-character analysis limit."
        )
    return sources
