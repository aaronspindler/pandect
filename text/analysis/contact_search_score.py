"""Compare a frozen contact sample with independent attributed writer profiles."""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import blake2b
from itertools import batched, islice
from math import isclose
from random import Random

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from text.analysis.attributed_sources import source_batches, writing_originals
from text.analysis.contact_search import identified_groups
from text.analysis.writing_match import CLEAR_GAP, FEATURES, _distance, _passage

STYLE_MATCH_METHOD = "six_habits_v1"
AUTHORSHIP_ESTIMATE_REASON = (
    "An authorship estimate requires independent validation "
    "on writing from known authors."
)


def _digest(words):
    return blake2b("\0".join(words).encode(), digest_size=16).digest()


@dataclass
class Measurements:
    counts: list = field(default_factory=lambda: [0] * len(FEATURES))
    words: int = 0
    distinct: set = field(default_factory=set)
    messages: int = 0

    def add(self, counts, words, distinct):
        self.counts = [a + b for a, b in zip(self.counts, counts, strict=True)]
        self.words += words
        if len(self.distinct) < 12:
            self.distinct.update(distinct)
        self.messages += 1

    @property
    def adequate(self):
        return self.words >= 30 and len(self.distinct) >= 12

    def rates(self):
        return [100 * count / self.words for count in self.counts] if self.words else []


def _rank_stability(messages, ranked, sample_adequate):
    """How often each fixed profile is uniquely closest when whole messages vary."""
    wins = Counter()
    trials = tied = insufficient = 0
    reason = ""
    if not sample_adequate:
        reason = "The contact sample needs more usable writing."
    elif len(messages) < 2:
        reason = "At least two contributing contact messages are needed."
    elif len(ranked) < 2:
        reason = "At least two writers need sufficient independent writing."
    else:
        random = Random(0)
        trials = 200
        for _ in range(trials):
            draw = Measurements()
            for counts, words, distinct in random.choices(messages, k=len(messages)):
                draw.add(counts, words, distinct)
            if not draw.adequate:
                insufficient += 1
                continue
            rates = draw.rates()
            distances = [_distance(rates, row["rates"]) for row in ranked]
            best = min(distances)
            nearest = [
                i
                for i, distance in enumerate(distances)
                if isclose(distance, best, rel_tol=0, abs_tol=1e-12)
            ]
            if len(nearest) == 1:
                wins[nearest[0]] += 1
            else:
                tied += 1
        if insufficient == trials:
            reason = "None of the resamples contained enough usable writing."
    for i, row in enumerate(ranked):
        row["closest_count"] = wins[i]
        row["closest_percent"] = None if reason else 100 * wins[i] / trials
    return {
        "method": "message_bootstrap_v1",
        "trials": trials,
        "tied": tied,
        "insufficient": insufficient,
        "reason": reason,
        "full_sample_tied": len(ranked) >= 2
        and isclose(
            ranked[0]["distance"], ranked[1]["distance"], rel_tol=0, abs_tol=1e-12
        ),
    }


def _overlaps_sample(db, keys):
    # Batches stay below SQLite's parameter limit even for a long message.
    for batch in batched(keys, 400, strict=False):
        slots = ",".join("?" for _ in batch)
        if db.execute(
            f"SELECT 1 FROM sample_wording WHERE digest IN ({slots}) LIMIT 1", batch
        ).fetchone():
            return True
    return False


def _contained_messages(words, phrases):
    """Yield complete short messages found in this usable wording."""
    for size, examples in phrases.items():
        for start in range(len(words) - size + 1):
            phrase = words[start : start + size]
            if phrase in examples:
                yield phrase


def _composed_of_short_messages(words, phrases):
    """An isolated common word cannot exclude a longer reference."""
    if not phrases:
        return False
    # Track reachable boundaries so overlapping one-to-three-word messages
    # cannot hide a valid decomposition or bridge a gap of original wording.
    ends = {0}
    for start in range(len(words)):
        if start not in ends:
            continue
        for size, examples in phrases.items():
            end = start + size
            if end <= len(words) and words[start:end] in examples:
                ends.add(end)
    return len(words) in ends


def score_contact_search(case, scope, snapshots, update_progress):
    count = scope["sample_count"]
    sample = Measurements()
    contributing = {}
    sample_copies = set()
    short_samples = defaultdict(set)
    tiny_samples = defaultdict(set)
    short_references = defaultdict(set)
    reference_owners = {}
    references = defaultdict(list)
    examined = Counter()
    processed = 0
    # An on-disk temporary index bounds worker memory independently of the
    # sample vocabulary. It contains only fingerprints and is removed on close.
    with closing(sqlite3.connect("")) as db:
        db.execute(
            "CREATE TABLE sample_wording (digest BLOB PRIMARY KEY) WITHOUT ROWID"
        )
        for batch in source_batches(case, scope, snapshots):
            group_ids = [
                source.item.pk
                for i, source in enumerate(batch, processed)
                if i >= count and source.item.recipient_id is None
            ]
            threads = (
                dict(
                    identified_groups(
                        case, writing_originals(case).filter(pk__in=group_ids)
                    ).values_list("pk", "thread")
                )
                if group_ids
                else {}
            )
            for source in batch:
                writer = str(source.item.sender_id)
                is_sample = processed < count
                processed += 1
                if is_sample:
                    if writer != scope["contact_id"] or (
                        scope["peer_id"]
                        and str(source.item.recipient_id) != scope["peer_id"]
                    ):
                        raise AnalysisError("source_changed")
                else:
                    if writer not in scope["candidates"]:
                        raise AnalysisError("source_changed")
                    examined[writer] += 1
                passage = _passage(source.text)
                if not passage.tokens:
                    continue
                signature = _digest(passage.tokens)
                # Distinct vocabulary is only used for the 12-word adequacy check.
                distinct = set(islice(dict.fromkeys(passage.tokens), 12))
                wording = (_digest(key) for key in passage.copy_keys if len(key) == 8)
                if is_sample:
                    if signature in sample_copies:
                        continue
                    sample_copies.add(signature)
                    size = len(passage.tokens)
                    if size < 8:
                        phrases = tiny_samples if size < 4 else short_samples
                        phrases[size].add(passage.tokens)
                    sample.add(passage.counts, len(passage.tokens), distinct)
                    contributing[source.id] = (passage.counts, size, distinct)
                    db.executemany(
                        "INSERT OR IGNORE INTO sample_wording VALUES (?)",
                        ((value,) for value in wording),
                    )
                elif (
                    signature not in sample_copies
                    and not any(_contained_messages(passage.tokens, short_samples))
                    and not _composed_of_short_messages(passage.tokens, tiny_samples)
                    and not _overlaps_sample(db, wording)
                ):
                    # Retain one copy per writer. If another writer has the same
                    # wording, neither profile should benefit from that message.
                    owner = reference_owners.setdefault(signature, writer)
                    if owner != writer:
                        reference_owners[signature] = None
                    if len(passage.tokens) < 8:
                        short_references[len(passage.tokens)].add(passage.tokens)
                    references[writer].append(
                        (
                            signature,
                            source.id,
                            passage.counts,
                            len(passage.tokens),
                            distinct,
                            source.item.recipient_id or threads.get(source.item.pk),
                        )
                    )
            update_progress(85 * processed // len(snapshots))

    # Check the reverse direction only for actual short reference messages.
    # Rereading the bounded sample avoids indexing every one-to-seven-word
    # subsequence across the contact's entire history.
    if short_references:
        checked = 0
        for batch in source_batches(case, scope, snapshots[:count]):
            for source in batch:
                for phrase in _contained_messages(
                    _passage(source.text).tokens, short_references
                ):
                    reference_owners[_digest(phrase)] = None
            checked += len(batch)
            update_progress(85 + 10 * checked // count)

    rates = sample.rates()
    ranked, excluded = [], []
    for person_id, available in scope["candidates"].items():
        profile = Measurements()
        ids, individual_rates, seen = [], [], set()
        conversations = set()
        unknown_conversation_messages = 0
        for signature, source_id, counts, length, distinct, conversation in references[
            person_id
        ]:
            if reference_owners[signature] != person_id or signature in seen:
                continue
            seen.add(signature)
            profile.add(counts, length, distinct)
            if conversation is None:
                unknown_conversation_messages += 1
            else:
                conversations.add(conversation)
            individual_rates.append([100 * n / length for n in counts])
            if len(ids) < 3:
                ids.append(source_id)
        row = {
            "person_id": person_id,
            "messages": profile.messages,
            "words": profile.words,
            "available": available,
            "examined": examined[person_id],
            "source_ids": ids,
            "conversations": len(conversations),
            "unknown_conversation_messages": unknown_conversation_messages,
        }
        if not profile.adequate or not sample.adequate:
            if not available:
                reason = (
                    "No eligible original writing outside the studied conversations."
                )
            elif not profile.adequate:
                reason = (
                    "Insufficient independent reference writing after size, "
                    "quotation and copy checks."
                )
            else:
                reason = "The contact sample has insufficient writing."
            excluded.append(row | {"reason": reason})
            continue
        profile_rates = profile.rates()
        distance = _distance(rates, profile_rates)
        radius = max(_distance(point, profile_rates) for point in individual_rates)
        ranked.append(
            row
            | {
                "distance": distance,
                "rates": profile_rates,
                "within_range": distance <= radius + CLEAR_GAP,
            }
        )
    ranked.sort(key=lambda row: (row["distance"], row["person_id"]))
    status = "inconclusive"
    if not sample.adequate:
        status = "insufficient"
        reason = (
            "The contact sample needs 30 usable words and 12 distinct words after "
            "exclusions."
        )
    elif not ranked:
        reason = (
            "No other person has enough independent original writing for comparison."
        )
    elif all(row["messages"] >= 2 and not row["within_range"] for row in ranked):
        status = "no_fit"
        reason = (
            "The sample fell outside the measured variation of every ranked "
            "writing profile."
        )
    elif len(ranked) == 1:
        reason = (
            "Only one other person has enough writing. Their style match is "
            "shown for comparison."
        )
    elif ranked[1]["distance"] - ranked[0]["distance"] < CLEAR_GAP:
        reason = "The sample is almost equally close to the two nearest writers."
    elif not ranked[0]["within_range"] or ranked[0]["messages"] < 2:
        reason = (
            "The nearest profile has too few distinct examples or the sample "
            "falls outside its observed variation."
        )
    else:
        status = "lead"
        reason = (
            "One person’s writing is closer on the measured habits than the other "
            "eligible profiles."
        )
    stability = _rank_stability(tuple(contributing.values()), ranked, sample.adequate)
    for row in ranked:
        distance = row["distance"]
        # Reserve zero for exact agreement without growing the saved distance
        # field. That lets the reader distinguish a near match from 100/100.
        row["distance"] = max(0.001, round(distance, 3)) if distance else 0.0
        row["rates"] = [round(x, 2) for x in row["rates"]]
    update_progress(98)
    exact = {
        "status": status,
        "reason": reason,
        "contact_id": scope["contact_id"],
        "ranked": ranked,
        "excluded": excluded,
        "other_people": len(scope["candidates"]),
        "sample_messages": count,
        "sample_skipped": scope["sample_skipped"],
        "sample_used": sample.messages,
        "sample_source_ids": list(contributing),
        "sample_words": sample.words,
        "style_match_method": STYLE_MATCH_METHOD,
        "authorship_estimate": {
            "reason": AUTHORSHIP_ESTIMATE_REASON,
        },
        "stability": stability,
        "sample_rates": [round(x, 2) for x in rates],
        "features": list(FEATURES),
        "reference_count": sum(examined.values()),
        "reference_available": sum(scope["candidates"].values()),
    }
    return output(
        reason,
        metrics={"sources_selected": len(snapshots), "people_compared": len(ranked)},
        warnings=[
            "Writing resemblance is an investigative lead. The writer may be "
            "absent from the case. Topic, language, audience, account sharing and "
            "editing can affect the result. The score is not an authorship "
            "probability."
        ],
        outcome="complete" if ranked else "insufficient",
    ) | {"contact_search": exact}
