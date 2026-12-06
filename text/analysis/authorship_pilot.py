"""Evaluate two fixed ways of comparing verified writing on held-out messages."""

import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from types import SimpleNamespace

from text.analysis.deterministic import _exclusion_spans
from text.analysis.shared import spread_indices
from text.analysis.writer_sequence import EPISODE_GAP, SequenceMessage
from text.analysis.writing_match import (
    CLEAR_GAP,
    Passage,
    _distance,
    _enough,
    _passage,
    _rates,
    _reference_states,
)

VERSION = "authorship-pilot-v1"
DEFAULT_COUNTS = (2, 5, 10, 25, 50, "all")
METHODS = ("writing_habits", "character_4gram")
OUTCOMES = (
    "correct_leads",
    "wrong_leads",
    "inconclusive",
    "insufficient_sample",
    "insufficient_reference",
)


@dataclass(frozen=True)
class CharacterVector:
    counts: Counter
    squared_norm: int

    @classmethod
    def from_counts(cls, counts):
        return cls(counts, sum(n * n for n in counts.values())) if counts else None


@dataclass(frozen=True)
class MeasuredMessage:
    original: SequenceMessage
    passage: Passage
    characters: CharacterVector | None


def _mask(names):
    terms = [
        r"(?:https?://|www\.)[^\s<>]+",
        r"[\w.+-]+@[\w.-]+\.\w+",
        r"\d+",
    ]
    terms.extend(
        rf"(?<!\w){re.escape(name)}(?!\w)"
        for name in sorted({name for name in names if name}, key=lambda n: (-len(n), n))
    )
    return re.compile("|".join(terms), re.IGNORECASE)


def _ngrams(body, mask):
    text = unicodedata.normalize("NFC", body)
    excluded = _exclusion_spans(SimpleNamespace(id="sample", text=text), {})
    counts = Counter()
    cursor = 0
    for end, next_start, _ in [*excluded, (len(text), len(text), "")]:
        segment = " ".join(mask.sub("\0", text[cursor:end]).split())
        counts.update(
            gram
            for i in range(len(segment) - 3)
            if "\0" not in (gram := segment[i : i + 4])
        )
        cursor = next_start
    return counts


def _prepared(histories, names):
    passages = {
        writer: [_passage(m.body, m.conversation) for m in messages]
        for writer, messages in enumerate(histories)
    }
    # Apply one shared exclusion policy before either method sees a test split.
    states = _reference_states(passages, (), exclude_all_copies=True)
    mask = _mask(names)
    return [
        [
            MeasuredMessage(
                message,
                passage,
                CharacterVector.from_counts(_ngrams(message.body, mask)),
            )
            for message, passage, state in zip(
                messages, passages[writer], states[writer], strict=True
            )
            if state == "used"
        ]
        for writer, messages in enumerate(histories)
    ]


def _folds(histories, writer):
    by_conversation = defaultdict(list)
    by_period = defaultdict(list)
    for message in histories[writer]:
        if message.original.conversation is not None:
            by_conversation[message.original.conversation].append(message)
    if len(by_conversation) > 1:
        for conversation, sample in by_conversation.items():
            references = [
                [
                    m
                    for m in history
                    if m.original.conversation is not None
                    and m.original.conversation != conversation
                ]
                for history in histories
            ]
            yield "across_conversations", sample, references
    elif by_conversation:
        conversation = next(iter(by_conversation))
        dated = sorted(
            (
                m.original.occurred_at,
                candidate,
                index,
                m,
            )
            for candidate, history in enumerate(histories)
            for index, m in enumerate(history)
            if m.original.conversation == conversation
            and m.original.occurred_at is not None
        )
        period, prior = 0, None
        for stamp, candidate, _, message in dated:
            if prior is not None and stamp - prior >= EPISODE_GAP:
                period += 1
            by_period[period].append((candidate, message))
            prior = stamp
        early = max(1, len(by_period) // 3)
        references = [
            [
                m
                for m in history
                if m.original.conversation is not None
                and m.original.conversation != conversation
            ]
            for history in histories
        ]
        for period in range(min(early, len(by_period))):
            for candidate, message in by_period[period]:
                references[candidate].append(message)
        for period in range(early, len(by_period)):
            sample = [m for candidate, m in by_period[period] if candidate == writer]
            if sample:
                yield "within_conversation", sample, references


def _select(messages, count):
    if count == "all":
        return messages
    if count > len(messages):
        return []
    return [messages[index] for index in spread_indices(len(messages), count)]


def _tokens(messages):
    return [word for message in messages for word in message.passage.tokens]


def _vector(messages, method):
    if method == "writing_habits":
        return _rates([m.passage for m in messages])
    if len(messages) == 1:
        return messages[0].characters
    counts = Counter()
    for message in messages:
        if message.characters is not None:
            counts.update(message.characters.counts)
    return CharacterVector.from_counts(counts)


def _gap(left, right, method):
    if method == "writing_habits":
        return _distance(left, right)
    length = math.sqrt(left.squared_norm * right.squared_norm)
    product = sum(n * right.counts[gram] for gram, n in left.counts.items())
    return max(0.0, 100 * (1 - product / length))


def _profile(messages, method):
    if len(messages) < 2 or not _enough(_tokens(messages)):
        return None
    profile = _vector(messages, method)
    if not profile:
        return None
    single = (_vector([message], method) for message in messages)
    distances = [_gap(vector, profile, method) for vector in single if vector]
    if len(distances) < 2:
        return None
    return profile, max(distances) + CLEAR_GAP


def _evaluate(sample, profiles, method, writer):
    if not sample or not _enough(_tokens(sample)):
        return "insufficient_sample", "insufficient_sample"
    vector = _vector(sample, method)
    if not vector:
        return "insufficient_sample", "insufficient_sample"
    distances = [
        (_gap(vector, profile[0], method), profile[1]) if profile is not None else None
        for profile in profiles
    ]
    # With two verified writers, withholding the known author leaves exactly one
    # named alternative. Measure profile fit without a runner-up comparison.
    alternative = distances[1 - writer]
    absent = "insufficient_reference"
    if alternative is not None:
        absent = "wrong_leads" if alternative[0] <= alternative[1] else "inconclusive"
    if None in distances:
        return "insufficient_reference", absent
    best = min(range(2), key=lambda index: distances[index][0])
    distance, bound = distances[best]
    margin = distances[1 - best][0] - distance
    if margin < CLEAR_GAP or distance > bound:
        return "inconclusive", absent
    return ("correct_leads" if best == writer else "wrong_leads"), absent


def run_pilot(histories, *, names=(), counts=DEFAULT_COUNTS):
    """Compare both methods on the same dated selections without modifying a case."""
    clean = _prepared(histories, names)
    rows = {}
    folds = []
    for i in range(2):
        writer_folds = list(_folds(clean, i))
        folds.append(
            {
                "writer": i + 1,
                "confirmed_messages": len(histories[i]),
                "messages_after_exclusions": len(clean[i]),
                "messages_without_conversation": sum(
                    m.original.conversation is None for m in clean[i]
                ),
                "messages_without_time": sum(
                    m.original.occurred_at is None for m in clean[i]
                ),
                "identified_conversations": len(
                    {
                        m.original.conversation
                        for m in clean[i]
                        if m.original.conversation is not None
                    }
                ),
                "across_conversation_folds": sum(
                    kind == "across_conversations" for kind, _, _ in writer_folds
                ),
                "within_conversation_folds": sum(
                    kind == "within_conversation" for kind, _, _ in writer_folds
                ),
            }
        )
        prior_references = None
        for kind, reserved, references in writer_folds:
            # Later periods from one conversation reuse the same reference profiles.
            if references is not prior_references:
                profiles = {
                    method: [_profile(history, method) for history in references]
                    for method in METHODS
                }
                prior_references = references
            for method in METHODS:
                for count in counts:
                    key = (i + 1, kind, method, count)
                    row = rows.setdefault(
                        key,
                        {
                            "writer": i + 1,
                            "holdout": kind,
                            "method": method,
                            "selected_count": count,
                            "folds": 0,
                            "usable_words": [],
                            "author_present": dict.fromkeys(OUTCOMES, 0),
                            "author_absent": dict.fromkeys(OUTCOMES[1:], 0),
                        },
                    )
                    sample = _select(reserved, count)
                    row["folds"] += 1
                    if sample:
                        row["usable_words"].append(len(_tokens(sample)))
                    present, absent = _evaluate(sample, profiles[method], method, i)
                    row["author_present"][present] += 1
                    row["author_absent"][absent] += 1
    for row in rows.values():
        lengths = row["usable_words"]
        row["usable_words"] = (
            {"min": min(lengths), "max": max(lengths)} if lengths else None
        )
        for scenario in ("author_present", "author_absent"):
            outcomes = row[scenario]
            outcomes["eligible"] = (
                row["folds"]
                - outcomes["insufficient_sample"]
                - outcomes["insufficient_reference"]
            )
    return {
        "method_version": VERSION,
        "message_counts": list(counts),
        "writers": folds,
        "rows": list(rows.values()),
        "limits": [
            "This two-writer pilot cannot establish an authorship probability or a "
            "minimum for other cases.",
            "When the author is absent, a wrong lead means the single alternative "
            "fit its reference variation. The case search requires a runner-up before "
            "reporting a lead.",
            "Several sample sizes can reuse the same test messages. "
            "A within-conversation fold tests that conversation only.",
        ],
    }
