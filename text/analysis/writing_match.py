"""Compare observable word habits and check their separation on held-out messages."""

import math
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import fmean
from types import SimpleNamespace

from text.analysis.deterministic import _exclusion_spans, has_sufficient_writing
from text.analysis.shared import FUNCTION_WORDS, WORD

# Each numerator counts words, so all six differences have the same unit.
FEATURES = (
    "Words beginning with a capital",
    "Words of three letters or fewer",
    "Words containing an apostrophe",
    "Words followed by a full stop, question mark or exclamation mark",
    "Words followed by a comma",
    "Words in the English function-word list",
)
ENDING = frozenset(".!?…。！？")
COMMA = frozenset(",，،")
MAX_TRIALS = 8
CLEAR_GAP = 1.0


@dataclass
class Passage:
    tokens: tuple
    counts: tuple
    copy_keys: set
    conversation: object


def _count_words(text, start, end, counts):
    segment = []
    for match in WORD.finditer(text, start, end):
        token = match.group()
        folded = token.casefold().replace("’", "'")
        following = text[match.end()] if match.end() < end else ""
        apostrophe = "'" in folded
        counts[0] += token[0].isupper()
        counts[1] += len(token) - apostrophe <= 3
        counts[2] += apostrophe
        counts[3] += following in ENDING
        counts[4] += following in COMMA
        counts[5] += folded in FUNCTION_WORDS
        segment.append(folded)
    return segment


def _passage(text, conversation=None, *, pasted=False):
    text = unicodedata.normalize("NFC", text)
    # Apply the same quoted-line, paired-quote and quotation-limit rules as a profile.
    exclusions = _exclusion_spans(SimpleNamespace(id="sample", text=text), {})
    tokens = []
    counts = [0] * len(FEATURES)
    keys = set()
    cursor = 0
    for end, next_start, _ in [*exclusions, (len(text), len(text), "")]:
        segment = _count_words(text, cursor, end, counts)
        if segment:
            width = min(8, len(segment))
            # A paste can concatenate several short reference messages.
            for size in range(1 if pasted else width, width + 1):
                keys.update(
                    tuple(segment[i : i + size]) for i in range(len(segment) - size + 1)
                )
        tokens.extend(segment)
        cursor = next_start
    return Passage(tuple(tokens), tuple(counts), keys, conversation)


def _enough(words):
    return has_sufficient_writing(
        {"words": len(words), "unique_words": len(set(words))}
    )


def _rates(passages):
    words = sum(len(p.tokens) for p in passages)
    return tuple(
        100 * sum(p.counts[i] for p in passages) / words for i in range(len(FEATURES))
    )


def _distance(first, second):
    return fmean(abs(a - b) for a, b in zip(first, second, strict=True))


def _held_out_sample(passages, size):
    # Whole messages from one conversation within 75–150% of the paste length.
    minimum = max(30, math.ceil(size * 0.75))
    maximum = size * 1.5
    start = 0
    words = 0
    for end, passage in enumerate(passages, 1):
        words += len(passage.tokens)
        while words > maximum:
            words -= len(passages[start].tokens)
            start += 1
        if words >= minimum:
            group = passages[start:end]
            if _enough([token for p in group for token in p.tokens]):
                return group
    return []


def _check_held_out(profiles, rows, size):
    training = {}
    for person_id, passages in profiles.items():
        row = rows[person_id]
        contexts = defaultdict(list)
        for passage in passages:
            if passage.conversation is not None:
                contexts[passage.conversation].append(passage)
        for context, writing in contexts.items():
            sample = _held_out_sample(writing, size)
            if not sample:
                continue
            # Exclude the entire test conversation for every sender. Unknown
            # threads only enter the live comparison.
            if context not in training:
                training[context] = {}
                for key, corpus in profiles.items():
                    remaining = [
                        p
                        for p in corpus
                        if p.conversation is not None and p.conversation != context
                    ]
                    if not _enough([token for p in remaining for token in p.tokens]):
                        break
                    training[context][key] = _rates(remaining)
            if len(training[context]) != len(profiles):
                continue
            sample_rates = _rates(sample)
            distances = {
                key: _distance(sample_rates, values)
                for key, values in training[context].items()
            }
            first, second = sorted(distances, key=distances.get)[:2]
            row["trials"] += 1
            if distances[second] - distances[first] >= CLEAR_GAP:
                rows[first]["selected_trials"] += 1
                if first == person_id:
                    row["correct"] += 1
                    row["max_correct_distance"] = max(
                        row["max_correct_distance"], distances[first]
                    )
            if row["trials"] == MAX_TRIALS:
                break


def _embedded_short_phrases(phrases):
    """Find complete short messages also present inside a longer reference."""
    lengths = {len(key) for key in phrases if len(key) < 8}
    found = set()
    for key in phrases:
        for length in lengths:
            if length >= len(key):
                continue
            for start in range(len(key) - length + 1):
                part = key[start : start + length]
                if part in phrases:
                    found.add(part)
    return found


def _reference_states(parsed, sample_keys, *, exclude_all_copies=False):
    """Mark quoted, copied and repeated reference writing before computing profiles."""
    # Reject wording shared between candidates, even for the first candidate read.
    owners = Counter()
    for passages in parsed.values():
        keys = (key for p in passages for key in p.copy_keys)
        owners.update(keys if exclude_all_copies else set(keys))

    embedded = _embedded_short_phrases(owners)
    result = {}
    for person_id, passages in parsed.items():
        used = set()
        states = []
        for passage in passages:
            if not passage.tokens:
                states.append("no_usable_words")
                continue
            if (
                not passage.copy_keys.isdisjoint(sample_keys)
                or not passage.copy_keys.isdisjoint(embedded)
                or not passage.copy_keys.isdisjoint(used)
                or any(owners[key] > 1 for key in passage.copy_keys)
            ):
                states.append("overlapping_wording")
                continue
            states.append("used")
            used.update(passage.copy_keys)
        result[person_id] = states
    return result


def compare_writing(sample, references):
    """Compare bounded lists of (conversation key, original message) per person."""
    query = _passage(sample, pasted=True)
    result = {
        "status": "insufficient",
        "leader_id": None,
        "nearest_id": None,
        "sample_words": len(query.tokens),
        "sample_unique": len(set(query.tokens)),
        "rows": [],
        "excluded": [],
        "reason": "",
    }
    if not _enough(query.tokens):
        result["reason"] = (
            "Paste at least 30 usable words, including 12 distinct words, "
            "from the same piece of writing. Quoted passages are excluded."
        )
        return result

    parsed = {
        key: [_passage(body, context) for context, body in bodies]
        for key, bodies in references.items()
    }
    usage = _reference_states(parsed, query.copy_keys)
    profiles = {}
    rows = {}
    reference_rates = {}
    sample_rates = _rates([query])
    for person_id, passages in parsed.items():
        states = usage[person_id]
        distinct = [
            p for p, state in zip(passages, states, strict=True) if state == "used"
        ]
        tokens = [token for passage in distinct for token in passage.tokens]
        coverage = {
            "person_id": person_id,
            "messages": len(distinct),
            "words": len(tokens),
            "omitted_copies": states.count("overlapping_wording"),
            "source_states": states,
        }
        if not _enough(tokens):
            result["excluded"].append(
                coverage
                | {"reason": "Fewer than 30 usable words or 12 distinct words."}
            )
            continue

        profiles[person_id] = distinct
        rates = reference_rates[person_id] = _rates(distinct)
        rows[person_id] = coverage | {
            "distance": round(_distance(sample_rates, rates), 1),
            "features": [
                {"label": label, "sample": round(a, 1), "reference": round(b, 1)}
                for label, a, b in zip(FEATURES, sample_rates, rates, strict=True)
            ],
            "trials": 0,
            "correct": 0,
            "selected_trials": 0,
            "max_correct_distance": 0.0,
        }

    ranked = sorted(rows, key=lambda key: _distance(sample_rates, reference_rates[key]))
    result["rows"] = [rows[key] for key in ranked]
    if len(ranked) < 2:
        result["reason"] = (
            "A ranking needs usable reference writing from at least two people."
        )
        return result

    _check_held_out(profiles, rows, len(query.tokens))
    first, second = ranked[:2]
    best = rows[first]
    result["status"] = "inconclusive"
    if (
        _distance(sample_rates, reference_rates[second])
        - _distance(sample_rates, reference_rates[first])
        < CLEAR_GAP
    ):
        result["reason"] = (
            "The two closest writing styles are less than one point apart."
        )
        return result
    result["nearest_id"] = first
    if any(row["trials"] < 3 for row in rows.values()):
        result["reason"] = (
            "Every person needs testable writing of a similar length from at least "
            "three different conversations before the lead can be supported."
        )
        return result
    if best["correct"] * 4 < 3 * max(best["trials"], best["selected_trials"]):
        result["reason"] = (
            "Held-out writing did not consistently distinguish the closest person "
            "from the other people compared."
        )
        return result
    # Check the paste against the same context-known material used by the
    # holdouts. Unidentified threads can contribute measurements but cannot
    # turn a change in rank into a supported result.
    known = {
        key: _distance(
            sample_rates, _rates([p for p in corpus if p.conversation is not None])
        )
        for key, corpus in profiles.items()
    }
    if any(
        distance - known[first] < CLEAR_GAP
        for key, distance in known.items()
        if key != first
    ):
        result["reason"] = (
            "The closest person changes or loses their clear lead when only "
            "messages with known conversations are compared."
        )
    elif (
        max(known[first], _distance(sample_rates, reference_rates[first]))
        > best["max_correct_distance"]
    ):
        result["reason"] = (
            "The sample is farther from the closest person’s writing than any "
            "of their correctly matched held-out samples."
        )
    else:
        result["status"] = "supported"
        result["leader_id"] = first
        result["reason"] = (
            "This person’s writing is closest on the measured habits, and the "
            "held-out checks support that lead within this group."
        )
    return result
