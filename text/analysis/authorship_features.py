"""Deterministic, context-balanced writing resemblance measurements."""

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from hashlib import blake2b
from types import SimpleNamespace

from text.analysis.deterministic import _exclusion_spans, has_sufficient_writing
from text.analysis.shared import FUNCTION_WORDS, WORD
from text.analysis.writing_match import FEATURES, _count_words, _distance, _passage

METHODS = ("writing_habits", "character_4gram", "topic_masked_4gram")
CHARACTER_METHODS = METHODS[1:]
GRAM_BUCKETS = 4096
MIN_DISTINCT = 12
CONTEXT_WORDS = 30
FORWARDED_BOUNDARY = re.compile(
    r"^[ \t]*(?:(?:-{2,}[ \t]*(?:forwarded|original) message[ \t]*-{2,})"
    r"|(?:begin forwarded message:))[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def fingerprint(words):
    return blake2b("\0".join(words).encode(), digest_size=16).digest()


@dataclass(frozen=True)
class WritingFeatures:
    tokens: tuple
    counts: tuple
    copy_keys: set
    character_counts: dict


def _content_pattern(match):
    token = match.group()
    folded = token.casefold().replace("’", "'")
    if folded in FUNCTION_WORDS:
        return token
    casing = "U" if token.isupper() else "T" if token[0].isupper() else "l"
    return "\ue000" + casing + ("'" if "'" in folded else "")


def _fourgrams(text):
    counts = Counter()
    for piece in text.split("\0"):
        for i in range(len(piece) - 3):
            code = blake2b(piece[i : i + 4].encode(), digest_size=2).digest()
            counts[int.from_bytes(code) % GRAM_BUCKETS] += 1
    return counts


class WritingMeasurer:
    """Measure one attributed passage before discarding its original wording."""

    def __init__(self, names=(), methods=METHODS):
        self.methods = tuple(methods)
        terms = [
            r"(?:https?://|www\.)[^\s<>]+",
            r"[\w.+-]+@[\w.-]+\.\w+",
            r"\d+",
        ]
        terms.extend(
            rf"(?<!\w){re.escape(name)}(?!\w)"
            for name in sorted(
                {
                    unicodedata.normalize("NFC", name.strip())
                    for name in names
                    if name.strip()
                },
                key=lambda name: (-len(name), name),
            )
        )
        self._mask = re.compile("|".join(terms), re.IGNORECASE)

    def measure(self, body):
        body = unicodedata.normalize("NFC", body)
        if forwarded := FORWARDED_BOUNDARY.search(body):
            body = body[: forwarded.start()]
        passage = _passage(body)
        counts = {}
        if passage.tokens and any(m in self.methods for m in CHARACTER_METHODS):
            counts = self._character_counts(body)
        return WritingFeatures(
            passage.tokens, passage.counts, passage.copy_keys, counts
        )

    def measure_document(self, segments):
        """Measure already-screened original spans without bridging exclusions."""
        result = WritingAggregate()
        for segment in segments:
            text = unicodedata.normalize("NFC", segment)
            counts = [0] * len(FEATURES)
            words = _count_words(text, 0, len(text), counts)
            if words:
                result.add_counts(
                    len(words), words, counts, self._character_counts(text, spans=())
                )
        result.passages = int(bool(result.words))
        return result

    def _character_counts(self, body, *, spans=None):
        counts = {
            method: Counter() for method in CHARACTER_METHODS if method in self.methods
        }
        if spans is None:
            spans = _exclusion_spans(SimpleNamespace(id="sample", text=body), {})
        cursor = 0
        for start, end, _ in [*spans, (len(body), len(body), "")]:
            text = " ".join(self._mask.sub("\0", body[cursor:start]).split())
            if "character_4gram" in counts:
                counts["character_4gram"].update(_fourgrams(text))
            if "topic_masked_4gram" in counts:
                counts["topic_masked_4gram"].update(
                    _fourgrams(WORD.sub(_content_pattern, text))
                )
            cursor = max(cursor, end)
        return counts


@dataclass
class WritingAggregate:
    """Streaming totals for one sample or one reference context."""

    words: int = 0
    passages: int = 0
    counts: list = field(default_factory=lambda: [0] * len(FEATURES))
    character_counts: dict = field(default_factory=dict)
    distinct: set = field(default_factory=set)

    def add(self, features):
        self.add_counts(
            len(features.tokens),
            features.tokens,
            features.counts,
            features.character_counts,
        )

    def add_counts(self, words, distinct, counts, character_counts):
        if not words:
            return
        self.words += words
        self.passages += 1
        for token in distinct:
            if len(self.distinct) >= MIN_DISTINCT:
                break
            self.distinct.add(token)
        self.counts = [
            left + right for left, right in zip(self.counts, counts, strict=True)
        ]
        for method, buckets in character_counts.items():
            self.character_counts.setdefault(method, Counter()).update(buckets)

    @property
    def adequate(self):
        return has_sufficient_writing(
            {"words": self.words, "unique_words": len(self.distinct)}
        )

    def vector(self, method):
        if method == "writing_habits":
            return (
                [100 * count / self.words for count in self.counts]
                if self.words
                else None
            )
        counts = self.character_counts.get(method)
        if not counts:
            return None
        norm = math.sqrt(sum(n * n for n in counts.values()))
        return {bucket: count / norm for bucket, count in counts.items()}


@dataclass
class WriterProfile:
    """Retain bounded normalized totals independent of the number of contexts."""

    words: int = 0
    passages: int = 0
    contexts: int = 0
    distinct: set = field(default_factory=set)
    _weight: float = 0.0
    _rates: list = field(default_factory=lambda: [0.0] * len(FEATURES))
    _vectors: dict = field(default_factory=dict)

    def add_group(self, group):
        if not group.words:
            return
        self.words += group.words
        self.passages += group.passages
        self.contexts += 1
        for token in sorted(group.distinct):
            if len(self.distinct) >= MIN_DISTINCT:
                break
            self.distinct.add(token)
        # A short context contributes proportionally. Established contexts carry
        # the same weight regardless of how many originals they contain.
        weight = min(1.0, group.words / CONTEXT_WORDS)
        self._weight += weight
        for index, rate in enumerate(group.vector("writing_habits")):
            self._rates[index] += weight * rate
        for method in CHARACTER_METHODS:
            if vector := group.vector(method):
                total = self._vectors.setdefault(method, Counter())
                for bucket, value in vector.items():
                    total[bucket] += weight * value

    @property
    def adequate(self):
        return has_sufficient_writing(
            {"words": self.words, "unique_words": len(self.distinct)}
        )

    def vector(self, method):
        if method == "writing_habits":
            return (
                [rate / self._weight for rate in self._rates] if self._weight else None
            )
        totals = self._vectors.get(method)
        if not totals:
            return None
        norm = math.sqrt(sum(value * value for value in totals.values()))
        return {bucket: value / norm for bucket, value in totals.items()}


def comparison_distance(query, reference, method):
    if method == "writing_habits":
        return _distance(query, reference)
    overlap = sum(value * reference.get(bucket, 0) for bucket, value in query.items())
    return 100 * max(0.0, 1.0 - overlap)


def _score_author(person_id, profile, query_vector, method):
    row = {
        "person_id": str(person_id),
        "words": profile.words,
        "messages": profile.passages,
        "conversations": profile.contexts,
    }
    reference = profile.vector(method) if profile.adequate else None
    if reference is None:
        return row | {"reason": "Insufficient eligible reference writing."}
    if query_vector is None:
        return row | {"reason": "The sample has insufficient usable writing."}
    distance = comparison_distance(query_vector, reference, method)
    return row | {"distance": distance, "style_match": 100 - distance}


def _ranked_report(rows, query_vector, method):
    ranked, excluded = [], []
    for row in rows:
        if "distance" in row:
            ranked.append(row)
        else:
            excluded.append(row)
    ranked.sort(key=lambda row: (row["distance"], row["person_id"]))
    excluded.sort(key=lambda row: row["person_id"])
    tied = len(ranked) > 1 and math.isclose(
        ranked[0]["distance"], ranked[1]["distance"], rel_tol=0, abs_tol=1e-12
    )
    if query_vector is None:
        reason = "The sample needs at least 30 usable words and 12 distinct words."
    elif not ranked:
        reason = "No case writer has enough eligible reference writing for comparison."
    elif tied:
        reason = "Several writers have the same closest style score."
    else:
        reason = "Closest writing style shown. An authorship fit requires validation."
    return {
        "status": "inconclusive" if ranked else "insufficient",
        "reason": reason,
        "ranked": ranked,
        "excluded": excluded,
        "nearest_id": ranked[0]["person_id"] if ranked and not tied else None,
        "full_sample_tied": tied,
        "method": method,
    }


def rank_authors(query, profiles, *, method="writing_habits"):
    """Rank resemblance, withhold any open-set fit verdict without calibration."""
    if method not in METHODS:
        raise ValueError("Unknown writing comparison method.")
    query_vector = query.vector(method) if query.adequate else None
    rows = (
        _score_author(person, profile, query_vector, method)
        for person, profile in profiles.items()
    )
    return _ranked_report(rows, query_vector, method)


def rank_author_methods(query, profiles):
    """Consume one writer's profile at a time and retain only its scores."""
    vectors = {
        method: query.vector(method) if query.adequate else None for method in METHODS
    }
    rows = {method: [] for method in METHODS}
    for person, profile in profiles:
        for method, vector in vectors.items():
            rows[method].append(_score_author(person, profile, vector, method))
    return {
        method: _ranked_report(rows[method], vector, method)
        for method, vector in vectors.items()
    }
