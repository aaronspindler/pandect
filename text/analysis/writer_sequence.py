"""One local style comparison for a sequence attributed to one of two writers."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from text.analysis.writing_match import (
    CLEAR_GAP,
    _distance,
    _enough,
    _passage,
    _rates,
    _reference_states,
)

VERSION = "writer-sequence-v1"
EPISODE_GAP = timedelta(hours=12)
MIN_TRIALS = 3


@dataclass(frozen=True)
class SequenceMessage:
    body: str
    conversation: object
    occurred_at: datetime | None


def _tokens(passages):
    return [word for passage in passages for word in passage.tokens]


def _confirmed(sample, references, conversation):
    queries = [_passage(m.body, pasted=True) for m in sample]
    sample_keys = {key for p in queries for key in p.copy_keys}
    short_queries = {p.tokens for p in queries if 0 < len(p.tokens) < 8}
    writing = {
        writer: [_passage(m.body, m.conversation) for m in messages]
        for writer, messages in references.items()
    }
    states = _reference_states(writing, sample_keys, exclude_all_copies=True)
    disputed_times = [
        m.occurred_at
        for m in sample
        if m.conversation == conversation and m.occurred_at
    ]
    if disputed_times:
        start = min(disputed_times) - EPISODE_GAP
        end = max(disputed_times) + EPISODE_GAP
    short_lengths = {len(phrase) for phrase in short_queries}
    for writer, messages in references.items():
        for i, (message, passage) in enumerate(
            zip(messages, writing[writer], strict=True)
        ):
            if (
                conversation is not None
                and disputed_times
                and message.conversation == conversation
                and message.occurred_at
                and start <= message.occurred_at <= end
            ):
                states[writer][i] = "disputed_period"
            elif short_queries and any(
                passage.tokens[j : j + size] in short_queries
                for size in short_lengths
                for j in range(len(passage.tokens) - size + 1)
            ):
                states[writer][i] = "overlapping_wording"
    # Repeated disputed messages cannot increase the usable sample size.
    unique = {}
    for passage in queries:
        if passage.tokens:
            unique.setdefault(passage.tokens, passage)
    return list(unique.values()), writing, states


def _split_references(writers, references, writing, states, conversation):
    """Keep the same fixed profiles for the disputed sequence and all test trials."""
    outside = {w: [] for w in writers}
    dated = []
    for w in writers:
        for i, message in enumerate(references[w]):
            if states[w][i] != "used" or message.conversation is None:
                continue
            if message.conversation != conversation:
                outside[w].append(writing[w][i])
            elif message.occurred_at:
                dated.append((message.occurred_at, w, message.body, writing[w][i]))
    # Split after inactivity across BOTH writers, so opposite sides of one exchange
    # cannot enter training and testing. Use at most one trial per writer per period.
    episodes = []
    previous = None
    for stamp, w, _, passage in sorted(dated, key=lambda item: item[:3]):
        if previous is None or stamp - previous >= EPISODE_GAP:
            episodes.append(defaultdict(list))
        episodes[-1][w].append(passage)
        previous = stamp
    # Wherever possible, withhold this entire conversation. If either writer needs
    # in-chat training, reserve the EARLIEST third of the episodes for training only.
    need_early = [w for w in writers if not _enough(_tokens(outside[w]))]
    cut = max(1, len(episodes) // 3) if need_early else 0
    for w in need_early:
        for episode in episodes[:cut]:
            outside[w].extend(episode[w])
    if episodes[cut:] and all(_enough(_tokens(outside[w])) for w in writers):
        return outside, episodes[cut:]
    return {
        w: [p for p, s in zip(writing[w], states[w], strict=True) if s == "used"]
        for w in writers
    }, []


def _trial(passages, count, words):
    """Use the first contiguous window matching the query's count and word range."""
    for i in range(len(passages) - count + 1):
        window = passages[i : i + count]
        tokens = _tokens(window)
        if 0.75 * words <= len(tokens) <= 1.5 * words and _enough(tokens):
            return window
    return []


def _classify(passages, profiles, radii):
    rates = _rates(passages)
    distances = [_distance(rates, profile) for profile in profiles]
    first = min(range(2), key=distances.__getitem__)
    gap = distances[1 - first] - distances[first]
    if gap < CLEAR_GAP:
        return (
            distances,
            None,
            gap,
            "The sequence is almost equally close to both writers. Its two "
            "distances differ by less than one percentage point.",
        )
    if distances[first] > radii[first] + CLEAR_GAP:
        return (
            distances,
            None,
            gap,
            "The sequence falls outside the observed variation of the closer writer’s "
            "reference messages.",
        )
    return distances, first, gap, ""


def compare_sequence(sample, references, conversation):
    """Compare bounded, confirmed references. Preserve writer and source order."""
    writers = list(references)
    if len(writers) != 2:
        raise ValueError("A sequence comparison requires exactly two writers.")
    query, writing, states = _confirmed(sample, references, conversation)
    words = _tokens(query)
    training, tests = _split_references(
        writers, references, writing, states, conversation
    )
    rows = []
    for w in writers:
        used = [p for p, s in zip(writing[w], states[w], strict=True) if s == "used"]
        roles = {id(p): "unused" for p in used}
        roles.update((id(p), "profile") for p in training[w])
        rows.append(
            {
                "person_id": w,
                "messages": len(used),
                "words": len(_tokens(used)),
                "conversations": len(
                    {p.conversation for p in used if p.conversation is not None}
                ),
                "context_messages": sum(
                    p.conversation == conversation
                    for p in used
                    if conversation is not None
                ),
                "profile_messages": len(training[w]),
                "source_states": [
                    roles.get(id(p), state)
                    for p, state in zip(writing[w], states[w], strict=True)
                ],
                "distance": None,
                "trials": 0,
                "test_conversations": 0,
                "favors_first": 0,
                "favors_second": 0,
                "inconclusive": 0,
                "as_strong": 0,
            }
        )
    result = {
        "version": VERSION,
        "status": "inconclusive",
        "leader_id": None,
        "reason": "",
        "sample_words": len(words),
        "rows": rows,
    }
    if not _enough(words) or any(not _enough(_tokens(training[w])) for w in writers):
        result["reason"] = (
            "The sequence and each writer’s reference need at least 30 usable words "
            "and 12 distinct words after exclusions."
        )
        return result
    profiles = [_rates(training[w]) for w in writers]
    # The largest per-message deviation is a conservative envelope around the
    # measured profile. Allow one measurement point of slack for a new sequence.
    radii = [
        max(_distance(_rates([p]), profile) for p in training[w])
        for w, profile in zip(writers, profiles, strict=True)
    ]
    distances, leader, gap, reason = _classify(query, profiles, radii)
    for index, row in enumerate(rows):
        row["distance"] = round(distances[index], 2)
        source_indices = {id(p): i for i, p in enumerate(writing[writers[index]])}
        for episode in tests:
            trial = _trial(episode[writers[index]], len(query), len(words))
            if trial:
                _, favored, trial_gap, _ = _classify(trial, profiles, radii)
                for passage in trial:
                    row["source_states"][source_indices[id(passage)]] = "tested"
                row["trials"] += 1
                row["test_conversations"] = 1
                outcome = (
                    ("favors_first", "favors_second")[favored]
                    if favored is not None
                    else "inconclusive"
                )
                row[outcome] += 1
                if leader is not None and favored == leader and trial_gap >= gap:
                    row["as_strong"] += 1
    if leader is None:
        result["reason"] = reason
        return result
    result.update(status="descriptive", leader_id=writers[leader])
    if conversation is None:
        result["reason"] = (
            "The disputed conversation is unknown, so its context could not be tested."
        )
    elif any(not row["context_messages"] for row in rows):
        result["reason"] = (
            "At least one writer has no usable confirmed examples from this "
            "conversation. Their writing in this setting could not be tested."
        )
    elif any(row["trials"] < MIN_TRIALS for row in rows):
        result["reason"] = (
            "Each writer needs comparable confirmed "
            "sequences from three or more held-out periods in this conversation."
        )
    elif any(
        row[field] * 4 < row["trials"] * 3
        for row, field in zip(rows, ("favors_first", "favors_second"), strict=True)
    ):
        result["reason"] = (
            "The checks did not reliably distinguish both writers in this conversation."
        )
    elif (
        rows[leader]["as_strong"] * rows[1 - leader]["trials"]
        <= rows[1 - leader]["as_strong"] * rows[leader]["trials"]
    ):
        result["reason"] = (
            "A lead this strong did not occur more "
            "often in the closer writer’s test sequences than in the other writer’s."
        )
    else:
        result.update(
            status="supported",
            reason=(
                "Comparable held-out sequences from both writers support this "
                "distinction within this conversation."
            ),
        )
    return result
