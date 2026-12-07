"""Prepare exact writing samples and trace linguistic comparisons to originals."""

import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from statistics import median
from types import SimpleNamespace

from text.analysis.deterministic import _exclusion_spans
from text.analysis.pair_observations import (
    CHOICES,
    FEATURES,
    SENTENCE_END,
    Measurement,
    measure,
)
from text.analysis.pair_observations import style_distance as style_distance
from text.analysis.shared import MAX_TEXT_CHARS, STOPWORDS, WORD
from text.analysis.written_communication import _EMAIL_HISTORY

LINGUISTIC_VERSION = "pair-linguistics-v2"
COPY_WORDS = 8
COPY_DESCRIPTIONS = {
    "original": "the same original text",
    "passage": "the same uninterrupted eight-word sequence",
    "words": "the same sequence of words in each included passage",
    "symbols": "identical included symbols",
}
_FOLLOWING_QUOTE = re.compile(r"[ \t\n]*>")


@dataclass(frozen=True)
class PreparedDocument:
    id: str
    text: str
    segments: tuple
    ranges: tuple
    exclusions: tuple
    words: int
    style: dict

    def example(self, span):
        """Return a short original excerpt and the full observed character range."""
        start, end = span
        excerpt_end = min(end, start + 100)
        a, b = next((a, b) for a, b in self.ranges if a <= start < end <= b)
        a, b = max(a, start - 120), min(b, excerpt_end + 120)
        for boundary in SENTENCE_END.finditer(self.text, a, start):
            a = boundary.end()
        if excerpt_end < end or self.text[excerpt_end - 1] in ".!?…。！？":
            b = excerpt_end
        elif boundary := SENTENCE_END.search(self.text, excerpt_end, b):
            b = boundary.end()
        return {
            "before": self.text[a:start].lstrip(),
            "after": self.text[excerpt_end:b].rstrip(),
            "document_id": self.id,
            "start": start,
            "end": excerpt_end,
            "text": self.text[start:excerpt_end],
            "observation_end": end,
        }

    def summary(self):
        return {
            "id": self.id,
            "sha256": sha256(self.text.encode()).hexdigest(),
            "original_length": len(self.text),
            "usable_characters": sum(map(len, self.segments)),
            "words": self.words,
            "included_ranges": self.ranges,
            "exclusions": self.exclusions,
        }


def _marked_ranges(text, exclusions):
    if not isinstance(exclusions, (list, tuple)) or len(exclusions) > 200:
        raise ValueError("Supply at most 200 marked exclusions per document.")
    spans = []
    for entry in exclusions:
        if not isinstance(entry, Mapping):
            raise ValueError("Each exclusion needs start, end and reason.")
        start, end, reason = (entry.get(key) for key in ("start", "end", "reason"))
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= len(text)
            or not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 160
        ):
            raise ValueError("Invalid exclusion range or reason in original text.")
        spans.append((start, end, reason))
    return spans


def included_ranges(text, *, exclusions=()):
    """Locate usable original character ranges without normalizing the evidence."""
    spans = _marked_ranges(text, exclusions)
    # Only this search copy adapts line endings. Character offsets are unchanged.
    lines = text.replace("\r\n", " \n").replace("\r", "\n")
    spans.extend(_exclusion_spans(SimpleNamespace(id="sample", text=lines), {}))
    for history in _EMAIL_HISTORY.finditer(lines):
        start, end = history.span()
        if history.group().lstrip().lower().startswith("on ") and (
            _FOLLOWING_QUOTE.match(lines, end)
        ):
            spans.append((start, end, "Quoted reply attribution line"))
            continue
        spans.append((start, len(text), "Forwarded or quoted message history"))
        break
    offset = 0
    for line in text.splitlines(keepends=True):
        if line.rstrip("\r\n") == "-- ":
            spans.append((offset, len(text), "Email signature delimiter and signature"))
            break
        offset += len(line)

    ranges = []
    cursor = 0
    exclusions = []
    for start, end, reason in sorted(set(spans)):
        if start > cursor:
            ranges.append((cursor, start))
        cursor = max(cursor, end)
        exclusions.append({"start": start, "end": end, "reason": reason})
    if cursor < len(text):
        ranges.append((cursor, len(text)))
    return tuple(ranges), tuple(exclusions)


def prepare_document(id, text, *, exclusions=()):
    if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
        raise ValueError("Supply document text within the analysis character limit.")
    if not isinstance(id, str) or not id.strip() or len(id) > 256:
        raise ValueError("Supply a document identifier of 1–256 characters.")
    try:
        text.encode()
    except UnicodeEncodeError as error:
        raise ValueError("Supply valid Unicode document text.") from error
    ranges, exclusions = included_ranges(text, exclusions=exclusions)
    style, words = measure(text, ranges)
    return PreparedDocument(
        id,
        text,
        tuple(text[a:b] for a, b in ranges),
        ranges,
        exclusions,
        words,
        style,
    )


def reference_prevalence(writers):
    """Among reference writers with an opportunity, count writers using each form."""
    results = {
        key: {
            "writers_with_feature": 0,
            "writers_with_opportunity": 0,
            "writers_examined": len(writers),
        }
        for key in FEATURES
    }
    for key in CHOICES:
        results[key]["writers_with_alternative"] = 0
    for documents in writers.values():
        documents = tuple(documents)
        for key, row in results.items():
            row["writers_with_feature"] += any(d.style[key].count for d in documents)
            row["writers_with_opportunity"] += any(
                d.style[key].denominator for d in documents
            )
            if key in CHOICES:
                row["writers_with_alternative"] += any(
                    d.style[key].count < d.style[key].denominator for d in documents
                )
    return results


def _wording(document):
    """Index exact (case-folded word) runs and shared content terms with offsets."""
    copies, terms = {("original", document.text): None}, {}
    term_counts = Counter()
    segment_words = []
    first_words = None
    for start, end in document.ranges:
        matches = list(WORD.finditer(document.text, start, end))
        words = [m.group().casefold().replace("’", "'") for m in matches]
        if words:
            segment_words.append(tuple(words))
            if first_words is None:
                first_words = (matches[0].start(), matches[-1].end())
        for word, match in zip(words, matches, strict=True):
            if len(word) >= 4 and word not in STOPWORDS:
                term_counts[word] += 1
                terms.setdefault(word, match.span())
        for i in range(len(words) - COPY_WORDS + 1):
            key = tuple(words[i : i + COPY_WORDS])
            copies.setdefault(
                ("passage", key),
                (matches[i].start(), matches[i + COPY_WORDS - 1].end()),
            )
    if segment_words:
        copies["words", tuple(segment_words)] = first_words
    else:
        # Exact punctuation/emoji copies have no word tokens for comparison.
        segments = document.segments
        for segment, span in zip(segments, document.ranges, strict=True):
            if segment.strip():
                copies["symbols", segments] = span
                break
    return copies, terms, term_counts


class DocumentGroups:
    """Union-find with stable representatives for reproducible component assignment."""

    def __init__(self, count):
        self.parent = list(range(count))

    def find(self, member):
        while member != self.parent[member]:
            self.parent[member] = self.parent[self.parent[member]]
            member = self.parent[member]
        return member

    def join(self, left, right):
        a, b = sorted((self.find(left), self.find(right)))
        self.parent[b] = a


def _source_groups(documents, wording):
    """Connect the same copy identities used to assess independence across sides."""
    owners = {}
    groups = DocumentGroups(len(documents))
    for index, (copies, _, _) in enumerate(wording):
        for key in copies:
            previous = owners.setdefault(key, index)
            if previous != index:
                groups.join(index, previous)
    return [groups.find(index) for index in range(len(documents))]


def copy_groups(documents):
    """Identify copy-linked documents in input order before splitting a corpus."""
    return _source_groups(documents, (_wording(doc) for doc in documents))


def _group_total(values, groups):
    """Sum one maximum per source group to avoid counting copies repeatedly."""
    maxima = {}
    for group, value in zip(groups, values, strict=True):
        maxima[group] = max(value, maxima.get(group, 0))
    return sum(maxima.values())


def _side_feature(documents, groups, key, *, use_alternative=False):
    values = [d.style[key] for d in documents]
    if use_alternative:
        # Used only when neither side chose the primary form. Here every
        # opportunity is also a cited instance of the alternative.
        values = [
            Measurement(v.denominator, v.denominator, v.opportunity, v.opportunity)
            for v in values
        ]
    grouped = defaultdict(dict)
    for doc, group, value in zip(documents, groups, values, strict=True):
        if value.denominator:
            grouped[group][doc.segments] = value
    group_rates = [
        median(v.count / v.denominator for v in unique.values())
        for unique in grouped.values()
    ]
    eligible = [v for v in values if v.denominator]
    examples = []
    represented = set()
    # Prefer counted forms across independent groups, then a choice's alternative.
    for anchor in ("occurrence", "opportunity") if key in CHOICES else ("occurrence",):
        for doc, group, value in zip(documents, groups, values, strict=True):
            span = getattr(value, anchor)
            if span and group not in represented and len(examples) < 3:
                examples.append(
                    doc.example(span)
                    | {
                        "is_occurrence": anchor == "occurrence",
                        "group_id": documents[group].id,
                    }
                )
                represented.add(group)
    return {
        "count": sum(v.count for v in values),
        "denominator": sum(v.denominator for v in eligible),
        "grouped_count": _group_total((v.count for v in values), groups),
        "grouped_opportunities": _group_total((v.denominator for v in values), groups),
        "documents_examined": len(documents),
        "documents_with_opportunity": len(eligible),
        "documents_with_feature": sum(bool(v.count) for v in values),
        "distinct_source_groups_with_feature": len(
            {g for g, v in zip(groups, values, strict=True) if v.count}
        ),
        "source_groups_with_opportunity": len(group_rates),
        "balanced_rate": median(group_rates) if group_rates else None,
        "example": examples[0] if examples else None,
        "examples": examples,
    }


def _shared_original_span(a, b):
    """Find an excerpt retained by both analyses of an identical original."""
    i = j = 0
    while i < len(a.ranges) and j < len(b.ranges):
        a_start, a_end = a.ranges[i]
        b_start, b_end = b.ranges[j]
        start, end = max(a_start, b_start), min(a_end, b_end)
        if start < end and a.text[start:end].strip():
            return start, end
        if a_end <= b_end:
            i += 1
        if b_end <= a_end:
            j += 1
    return None


def _copy_cautions(left, right, left_wording, right_wording):
    for a, (a_keys, _, _) in zip(left, left_wording, strict=True):
        for b, (b_keys, _, _) in zip(right, right_wording, strict=True):
            shared = a_keys.keys() & b_keys.keys()
            if not shared:
                continue
            # Use one reproducible citation per overlapping pair in either order.
            key = min(shared)
            if key[0] == "original":
                span = _shared_original_span(a, b)
                examples = [doc.example(span) for doc in (a, b)] if span else []
            else:
                examples = [a.example(a_keys[key]), b.example(b_keys[key])]
            description = COPY_DESCRIPTIONS[key[0]]
            detail = f"{a.id} and {b.id} contain {description}. "
            if examples:
                detail += "Quotation, copying or a shared template could raise scores."
            else:
                detail += "Their included ranges contain no common excerpt."
            yield {
                "code": "shared_wording",
                "blocks_calibration": True,
                "document_ids": [a.id, b.id],
                "description": description,
                "detail": detail,
                "examples": examples,
            }


def _cautions(left, right, left_wording, right_wording, groups, group_words):
    cautions = []
    for code, detail, applies in (
        (
            "exclusions",
            "Marked or quoted material was excluded. Unmarked quotations, signatures "
            "or templates may remain.",
            any(d.exclusions for d in (*left, *right)),
        ),
        (
            "repeated_document",
            "Some documents repeat wording within one side. Source-group counts "
            "combine identical documents and shared eight-word runs.",
            any(len(set(g)) < len(g) for g in groups),
        ),
        (
            "sparse",
            "At least one side has fewer than 30 usable words after counting each "
            "source group by its longest document. Additional writing could change "
            "the observed rates.",
            min(group_words) < 30,
        ),
    ):
        if applies:
            cautions.append({"code": code, "detail": detail, "examples": []})
    term_maps = []
    for documents, indexes in ((left, left_wording), (right, right_wording)):
        counts, terms = Counter(), {}
        for doc, (_, term_spans, term_counts) in zip(documents, indexes, strict=True):
            counts.update(term_counts)
            for term, span in term_spans.items():
                terms.setdefault(term, (doc, span))
        term_maps.append((terms, counts))
    cautions.extend(_copy_cautions(left, right, left_wording, right_wording))
    (left_terms, left_counts), (right_terms, right_counts) = term_maps
    shared = left_terms.keys() & right_terms.keys()
    if shared:
        term = min(
            shared, key=lambda t: (-min(left_counts[t], right_counts[t]), -len(t), t)
        )
        if len(shared) == 1 and min(left_counts[term], right_counts[term]) < 2:
            return cautions
        cautions.append(
            {
                "code": "shared_vocabulary",
                "detail": (
                    f"Both sides use “{term[:60]}”. Shared subject matter may "
                    "contribute to resemblance."
                ),
                "examples": [
                    mapping[term][0].example(mapping[term][1])
                    for mapping in (left_terms, right_terms)
                ],
            }
        )
    return cautions


def _observation_groups(rows):
    """Group overlapping primary citations while keeping each feature count."""
    groups = []
    for row in rows:
        anchors = [row[side]["example"] for side in ("left", "right")]
        for group in groups:
            if group["relevance"] != row["relevance"]:
                continue
            common = [None, None]
            for i, (span, ex) in enumerate(zip(group["overlap"], anchors, strict=True)):
                if ex and span and ex["document_id"] == span[0]:
                    start, end = max(ex["start"], span[1]), min(ex["end"], span[2])
                    if start < end:
                        common[i] = (span[0], start, end)
            if any(common):
                group["overlap"] = common
                group["features"].append(row["feature"])
                break
        else:
            groups.append(
                {
                    "relevance": row["relevance"],
                    "features": [row["feature"]],
                    "overlap": [
                        (e["document_id"], e["start"], e["end"]) if e else None
                        for e in anchors
                    ],
                }
            )
    return [
        {
            "relevance": g["relevance"],
            "features": g["features"],
            "shared_citation_sides": [
                side
                for side, span in zip(("left", "right"), g["overlap"], strict=True)
                if len(g["features"]) > 1 and span
            ],
        }
        for g in groups
    ]


def linguistic_report(left_docs, right_docs, *, reference=None):
    sides = [tuple(left_docs), tuple(right_docs)]
    if any(len({d.id for d in docs}) != len(docs) for docs in sides):
        raise ValueError("Each document identifier must occur once within its side.")
    wording = [[_wording(doc) for doc in docs] for docs in sides]
    groups = [
        _source_groups(docs, index) for docs, index in zip(sides, wording, strict=True)
    ]
    group_words = [
        _group_total((doc.words for doc in side), group)
        for side, group in zip(sides, groups, strict=True)
    ]
    rows = []
    for key, spec in FEATURES.items():
        alternative = key in CHOICES and not any(
            doc.style[key].count for side in sides for doc in side
        )
        a, b = [
            _side_feature(docs, g, key, use_alternative=alternative)
            for docs, g in zip(sides, groups, strict=True)
        ]
        rates = [a["balanced_rate"], b["balanced_rate"]]
        if None in rates or not (a["count"] or b["count"]):
            continue
        delta = abs(rates[0] - rates[1])
        # Display rule only. Joint absences give no positive support.
        match = min(rates) > 0 and delta <= 0.25 * max(rates)
        if not match and delta == 0:
            continue
        population = (reference or {}).get(key)
        label = spec.label
        if alternative:
            first, other = CHOICES[key]
            label = f"“{other}” among “{first}” / “{other}”"
            if population:
                population = population | {
                    "writers_with_feature": population["writers_with_alternative"]
                }
        distinctive = "Distinctiveness is unknown."
        if population and population["writers_with_opportunity"]:
            distinctive = (
                f"Observed in {population['writers_with_feature']} of "
                f"{population['writers_with_opportunity']} reference writers "
                "with an opportunity."
            )
        rows.append(
            {
                "feature": key,
                "label": label,
                "family": spec.family,
                "denominator_label": spec.denominator,
                "relevance": "match" if match else "difference",
                "left": a,
                "right": b,
                "reference": population,
                "distinctiveness": distinctive,
                "model_input": True,
                "sparse": min(a["grouped_opportunities"], b["grouped_opportunities"])
                < 5
                or a["grouped_count"] + b["grouped_count"] < 3,
            }
        )
    # Surface corroborated choices and contrasts before broad length observations.
    rows.sort(
        key=lambda r: (
            not (
                r["feature"] in CHOICES
                and min(r[side]["grouped_opportunities"] for side in ("left", "right"))
                >= 2
            ),
            r["sparse"],
            r["family"] not in ("contraction", "spelling", "punctuation"),
            -min(
                r[side]["source_groups_with_opportunity"] for side in ("left", "right")
            ),
            -abs(r["left"]["balanced_rate"] - r["right"]["balanced_rate"])
            if r["relevance"] == "difference"
            else -min(
                r[side]["distinct_source_groups_with_feature"]
                for side in ("left", "right")
            ),
            r["feature"],
        )
    )
    return {
        "version": LINGUISTIC_VERSION,
        "findings": rows,
        "observation_groups": _observation_groups(rows),
        "source_group_words": group_words,
        "cautions": _cautions(*sides, *wording, groups, group_words),
        "interpretation": (
            "Counts and denominators include every supplied document. Each rate is "
            "the median across source groups with opportunities. Within each group, "
            "it is the median across unique included texts with opportunities. "
            "A sparse finding has fewer than five opportunities on either side or "
            "fewer than three occurrences in total, counting only the largest "
            "opportunity and occurrence counts in each source group. "
            "A match means both median rates are positive and within 25% of the "
            "larger rate. Each observation explains the style measurement. Counting "
            "it again would give the same observation extra weight. Source groups "
            "join documents with identical tokens or shared eight-word runs. "
            "Separate documents can depend on the same conversation, editor or "
            "template. English word lists and punctuation-based sentence boundaries "
            "limit interpretation."
        ),
    }
