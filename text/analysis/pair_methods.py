"""Copy-group-balanced measurements for two independently supplied writings."""

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from statistics import median

METHOD_VERSION = "pair-methods-v2"
CHARACTER_MODEL_VERSION = "character-4gram-tfidf-v1"
MAX_DOCUMENT_CHARS = 6_000
MAX_BUNDLE_DOCS = 8
PPM_ORDER = 3
UNICODE_ALPHABET_SIZE = 0x110000
EMBEDDING_NAME = "AnnaWegmann/Style-Embedding"
DEFAULT_CORPUS = "pandect-synthetic-english-v1"
SCORES = (
    "char_cosine",
    "ppm_a_to_b",
    "ppm_b_to_a",
    "ppm_mean",
    "ppm_difference",
    "style_distance",
)

# Authored examples solely for an offline, descriptive character vocabulary.
# These have neither author labels nor an estimable population frequency.
_REFERENCE_TEXTS = (
    "I can't find the note. Did you leave it by the old window or on the table?",
    "I'll bring some things with me when I come back. We should get there by ten.",
    "The report was ready the next morning. A copy went out by mail on Friday.",
    "When the meeting ends, can we take a walk? There's a quiet path near here.",
    "There are three ways to reach the station; none of them will take very long.",
    "Thanks for asking! Yes, that time works for us too. See you there :)",
    "I was thinking about this earlier... maybe we could try it again tomorrow?",
    "They were going to change the colour, but in the end they kept the original.",
    "After lunch we compared the two lists. Each person checked a different page.",
    "oh wow!! i didn't know that. if you're still around later, let me know.",
    "It is difficult to tell from a photograph alone. Please send the measurements.",
    "We do not have another appointment today. I cannot confirm the date just yet.",
)


def _gram_counts(segments):
    return Counter(
        segment[index : index + 4]
        for segment in segments
        for index in range(len(segment) - 3)
    )


def _fit_counts(counts):
    from sklearn.feature_extraction import DictVectorizer
    from sklearn.feature_extraction.text import TfidfTransformer

    vectorizer = DictVectorizer()
    matrix = vectorizer.fit_transform(counts)
    if not matrix.shape[1]:
        raise ValueError("Training documents need at least one character four-gram.")
    transformer = TfidfTransformer().fit(matrix)
    return {
        "version": CHARACTER_MODEL_VERSION,
        "terms": vectorizer.feature_names_,
        "idf": transformer.idf_.tolist(),
        "training_documents": matrix.shape[0],
    }


def fit_character_model(documents):
    """Fit smoothed IDF on training documents only. Return inert JSON data."""
    return _fit_counts(_gram_counts(doc.segments) for doc in documents)


@cache
def default_character_model():
    """Fit only the fixed synthetic training set, once per process."""
    model = _fit_counts(_gram_counts((text,)) for text in _REFERENCE_TEXTS)
    return model | {"corpus": DEFAULT_CORPUS}


class _PPM:
    """Static order-3 PPM-C with full symbol exclusion and uniform order -1."""

    def __init__(self, segments):
        self.events = Counter()
        for segment in segments:
            self.events.update(
                segment[max(0, index - PPM_ORDER) : index + 1]
                for index in range(len(segment))
            )
        self.characters = self.events.total()
        counts = defaultdict(Counter)
        for event, occurrences in self.events.items():
            for start in range(len(event)):
                counts[event[start:-1]][event[-1]] += occurrences
        self.contexts = {
            key: (counts, counts.total()) for key, counts in counts.items()
        }

    def _bits(self, event):
        character = event[-1]
        excluded = set()
        bits = 0.0
        # Escape from the longest available context, excluding symbols already
        # tested from every shorter order. The model stays fixed on the source.
        for start in range(len(event)):
            context = self.contexts.get(event[start:-1])
            if context is None:
                continue
            counts, total = context
            omitted = excluded.intersection(counts)
            types = len(counts) - len(omitted)
            if not types:
                continue
            denominator = total - sum(counts[c] for c in omitted) + types
            if character in counts:
                return bits + math.log2(denominator / counts[character])
            bits += math.log2(denominator / types)
            excluded.update(counts)
        return bits + math.log2(UNICODE_ALPHABET_SIZE - len(excluded))

    def cross_entropy(self, target):
        return (
            math.fsum(self._bits(event) * n for event, n in target.events.items())
            / target.characters
        )


class LocalStyleEmbedding:
    """Optional CPU adapter for an explicitly downloaded Hugging Face snapshot."""

    def __init__(self, directory, revision):
        path = Path(directory).resolve()
        if (
            not re.fullmatch(r"[a-f0-9]{40}", revision)
            or not path.is_dir()
            or path.name != revision
            or path.parent.name != "snapshots"
            or path.parent.parent.name != "models--AnnaWegmann--Style-Embedding"
        ):
            raise ValueError(
                "Supply the local AnnaWegmann/Style-Embedding snapshot directory "
                "and its matching full commit revision."
            )
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise ValueError(
                "Install sentence-transformers for style embeddings."
            ) from exc
        self.model = SentenceTransformer(
            str(path), device="cpu", local_files_only=True, trust_remote_code=False
        )
        self.identity = {"model": EMBEDDING_NAME, "revision": revision}

    def encode(self, segments):
        import numpy as np

        # RoBERTa uses byte-level BPE. A UTF-8 byte bound fits even text with
        # one token per byte. Never let the model silently truncate a passage.
        budget = (
            self.model.max_seq_length
            - self.model.tokenizer.num_special_tokens_to_add(pair=False)
        )
        chunks = []
        for segment in segments:
            start = used = 0
            for index, character in enumerate(segment):
                size = len(character.encode("utf-8"))
                if used + size > budget:
                    chunks.append(segment[start:index])
                    start, used = index, 0
                used += size
            if start < len(segment):
                chunks.append(segment[start:])
        vectors = self.model.encode(
            chunks, normalize_embeddings=True, show_progress_bar=False, batch_size=8
        )
        return np.average(vectors, axis=0, weights=[len(chunk) for chunk in chunks])


@dataclass
class _Measurement:
    document: object
    characters: object
    ppm: _PPM | None
    embedding: object
    matched_grams: int
    total_grams: int


def _medians(scores):
    """Summarize comparable measurements; missing values have no numerical vote."""
    result = {}
    coverage = {}
    for name in scores[0]:
        values = [row[name] for row in scores if row[name] is not None]
        result[name] = median(values) if values else None
        coverage[name] = len(values)
    if coverage["ppm_mean"]:
        ab, ba = result["ppm_a_to_b"], result["ppm_b_to_a"]
        result["ppm_mean"] = (ab + ba) / 2
        result["ppm_difference"] = abs(ab - ba)
    return result, coverage


def summarize_group_pairs(document_pairs):
    """Use the same group-balanced estimator for labeled trials and case comparisons."""
    grouped = defaultdict(list)
    for pair in document_pairs:
        if pair["included_in_summary"]:
            grouped[pair["a_group"], pair["b_group"]].append(pair["scores"])
    group_pairs = []
    coverage = Counter()
    for (a_group, b_group), rows in grouped.items():
        scores, measured = _medians(rows)
        coverage.update(measured)
        group_pairs.append({"a_group": a_group, "b_group": b_group, "scores": scores})
    scores, group_coverage = _medians([pair["scores"] for pair in group_pairs])
    return {
        "scores": scores,
        "coverage": dict(coverage),
        "group_coverage": group_coverage,
        "group_pairs": group_pairs,
        "group_pair_count": len(group_pairs),
    }


def _sensitivity(summary, documents):
    omissions = []
    for side, group_key in (("left", "a_group"), ("right", "b_group")):
        members = defaultdict(list)
        for doc in documents[side]:
            members[doc["group_id"]].append(doc["document_id"])
        if len(members) < 2:
            continue
        for group, ids in members.items():
            remaining = [
                pair["scores"]
                for pair in summary["group_pairs"]
                if pair[group_key] != group
            ]
            scores, _ = _medians(remaining)
            omissions.append(
                {"side": side, "group_id": group, "document_ids": ids, "scores": scores}
            )
    ranges = {}
    for name in summary["scores"]:
        values = [r["scores"][name] for r in omissions if r["scores"][name] is not None]
        ranges[name] = {
            "min": min(values, default=None),
            "max": max(values, default=None),
            "measured": len(values),
        }
    return {"omissions": omissions, "ranges": ranges}


class PairScorer:
    def __init__(self, character_model, *, embedding=None):
        import numpy as np
        import sklearn
        from sklearn.feature_extraction import DictVectorizer
        from sklearn.feature_extraction.text import TfidfTransformer

        terms = character_model["terms"]
        idf = np.asarray(character_model["idf"], dtype=float)
        if (
            character_model["version"]
            not in (CHARACTER_MODEL_VERSION, "pair-methods-v1")
            or not terms
            or any(not isinstance(term, str) or len(term) != 4 for term in terms)
            or len(set(terms)) != len(terms)
            or idf.shape != (len(terms),)
            or not np.all(np.isfinite(idf) & (idf >= 1))
        ):
            raise ValueError("Invalid frozen character four-gram model.")
        self.vectorizer = DictVectorizer()
        self.vectorizer.feature_names_ = list(terms)
        self.vectorizer.vocabulary_ = {term: i for i, term in enumerate(terms)}
        self.transformer = TfidfTransformer()
        self.transformer.idf_ = idf
        self.embedding = embedding
        model_bytes = json.dumps([terms, idf.tolist()], separators=(",", ":")).encode()
        self.character_metadata = {
            "sha256": hashlib.sha256(model_bytes).hexdigest(),
            "corpus": character_model.get("corpus", "Supplied training partition"),
            "version": CHARACTER_MODEL_VERSION,
            "training_documents": character_model["training_documents"],
            "vocabulary_size": len(terms),
            "scikit_learn_version": sklearn.__version__,
        }

    def prepare(self, document):
        characters, matched_grams, total_grams = self.prepare_characters(document)
        enough = sum(map(len, document.segments)) >= 4 and any(
            segment.strip() for segment in document.segments
        )
        ppm = _PPM(document.segments) if enough else None
        embedding = (
            self.embedding.encode(document.segments)
            if self.embedding and enough
            else None
        )
        return _Measurement(
            document, characters, ppm, embedding, matched_grams, total_grams
        )

    def prepare_characters(self, document):
        """Return the normalized TF-IDF row and its matched/total gram occurrences."""
        if len(document.text) > MAX_DOCUMENT_CHARS:
            raise ValueError(
                f"A document can contain up to {MAX_DOCUMENT_CHARS} characters."
            )
        gram_counts = _gram_counts(document.segments)
        total_grams = gram_counts.total()
        counts = self.vectorizer.transform([gram_counts])
        matched_grams = int(counts.sum())
        vector = None
        if counts.nnz and any(segment.strip() for segment in document.segments):
            vector = self.transformer.transform(counts)
        return vector, matched_grams, total_grams

    def compare(self, left, right):
        from sklearn.metrics.pairwise import cosine_similarity

        from text.analysis.pair_linguistics import style_distance

        scores = dict.fromkeys(SCORES)
        if left.characters is not None and right.characters is not None:
            cosine = cosine_similarity(left.characters, right.characters)[0, 0]
            scores["char_cosine"] = min(1.0, max(0.0, float(cosine)))
        if left.ppm and right.ppm:
            ab = left.ppm.cross_entropy(right.ppm)
            ba = right.ppm.cross_entropy(left.ppm)
            scores.update(
                ppm_a_to_b=ab,
                ppm_b_to_a=ba,
                ppm_mean=(ab + ba) / 2,
                ppm_difference=abs(ab - ba),
            )
        scores["style_distance"] = style_distance(left.document, right.document)
        if self.embedding:
            value = None
            if left.embedding is not None and right.embedding is not None:
                value = float(
                    cosine_similarity([left.embedding], [right.embedding])[0, 0]
                )
            scores["embedding_cosine"] = value
        return scores

    def _bundle(self, documents):
        if not 1 <= len(documents) <= MAX_BUNDLE_DOCS:
            raise ValueError(f"Supply one to {MAX_BUNDLE_DOCS} documents per side.")
        if len({doc.id for doc in documents}) != len(documents):
            raise ValueError("Use unique document IDs within each side.")
        if any(len(doc.text) > MAX_DOCUMENT_CHARS for doc in documents):
            raise ValueError(
                f"A document can contain up to {MAX_DOCUMENT_CHARS} characters."
            )
        from text.analysis.pair_linguistics import copy_groups

        # The linguistic rule also connects lightly edited passages. Exact
        # copies with no word tokens (e.g. emoji-only texts) share one group.
        groups = copy_groups(documents)
        seen = {}
        bundle = []
        for doc, group in zip(documents, groups, strict=True):
            if doc.segments in seen:
                measured, group_id = seen[doc.segments]
                duplicate = True
            else:
                group_id = documents[group].id
                measured = self.prepare(doc)
                seen[doc.segments] = (measured, group_id)
                duplicate = False
            bundle.append((doc.id, group_id, measured, duplicate))
        return bundle

    def score_bundles(self, left_docs, right_docs):
        left = self._bundle(left_docs)
        right = self._bundle(right_docs)
        character_coverage = {}
        for side, bundle in (("left", left), ("right", right)):
            character_coverage[side] = [
                {
                    "document_id": doc_id,
                    "group_id": group_id,
                    "matched": m.matched_grams,
                    "total": m.total_grams,
                    "fraction": m.matched_grams / m.total_grams
                    if m.total_grams
                    else None,
                }
                for doc_id, group_id, m, _ in bundle
            ]
        pairs = []
        measured_pairs = {}
        for a_id, a_group, a, duplicate_a in left:
            for b_id, b_group, b, duplicate_b in right:
                key = a.document.id, b.document.id
                if key not in measured_pairs:
                    measured_pairs[key] = self.compare(a, b)
                pairs.append(
                    {
                        "a": a_id,
                        "b": b_id,
                        "a_group": a_group,
                        "b_group": b_group,
                        "scores": measured_pairs[key],
                        "included_in_summary": not (duplicate_a or duplicate_b),
                    }
                )
        summary = summarize_group_pairs(pairs)
        return {
            "method_version": METHOD_VERSION,
            "character_model": self.character_metadata,
            "ppm_order": PPM_ORDER,
            "embedding_model": self.embedding.identity if self.embedding else None,
            "document_pairs": pairs,
            "character_coverage": character_coverage,
            "sensitivity": _sensitivity(summary, character_coverage),
            **summary,
            "aggregation": (
                "Each pair of copy-linked groups contributes its median score across "
                "distinct included texts. The overall score is the median across "
                "measurable group pairs. PPM mean and difference use the median "
                "directional entropies. Omission ranges remove one complete group "
                "from a side with at least two groups."
            ),
        }
