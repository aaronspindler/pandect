"""Compare two bounded groups of original writing using local, frozen methods."""

from django.core.exceptions import ValidationError

from core.analysis.sources import output
from text.analysis.deterministic import _exclusion_spans, has_sufficient_writing
from text.analysis.pair_linguistics import linguistic_report, prepare_document
from text.analysis.pair_methods import (
    MAX_BUNDLE_DOCS,
    MAX_DOCUMENT_CHARS,
    PairScorer,
    default_character_model,
)
from text.analysis.pair_report import human_report as human_report
from text.analysis.shared import WORD


def _side(documents, group_words):
    distinct = {
        match.group().casefold()
        for doc in documents
        for segment in doc.segments
        for match in WORD.finditer(segment)
    }
    metrics = {"words": group_words, "unique_words": len(distinct)}
    return {
        "words": sum(doc.words for doc in documents),
        "source_group_words": metrics["words"],
        "unique_words": len(distinct),
        "adequate": has_sufficient_writing(metrics),
        "documents": [doc.summary() for doc in documents],
    }


def compare_documents(
    left,
    right,
    *,
    artifact=None,
    population=None,
    language=None,
    genres=(),
    base_rate=None,
    independent_sources=False,
    homogeneous_bundles=False,
    reference_other_writers=False,
    embedding=None,
):
    """Compare prepared documents, optionally with a calibrated model."""
    from text.analysis.pair_training import probability_report, validate_artifact

    if any(not 1 <= len(side) <= MAX_BUNDLE_DOCS for side in (left, right)):
        raise ValueError(f"Select one to {MAX_BUNDLE_DOCS} documents per sample.")
    if artifact is not None:
        validate_artifact(artifact)
    documents = [*left, *right]
    if any(len(doc.text) > MAX_DOCUMENT_CHARS for doc in documents):
        raise ValueError(
            f"Each original must have at most {MAX_DOCUMENT_CHARS:,} characters."
        )
    if len({doc.id for doc in documents}) != len(documents):
        raise ValueError("Give each source document a distinct identifier.")
    char_model = (
        artifact["character_model"]
        if artifact is not None
        else default_character_model()
    )
    measurements = PairScorer(char_model, embedding=embedding).score_bundles(
        left, right
    )
    corpus = artifact["corpus"] if artifact is not None else None
    comparable_reference = (
        corpus
        and corpus["population"] == population
        and corpus["language"] == language
        and corpus["provenance"] == "verified"
        and reference_other_writers
    )
    linguistics = linguistic_report(
        left,
        right,
        reference=artifact.get("reference_prevalence")
        if comparable_reference
        else None,
    )
    sides = [
        _side(group, words)
        for group, words in zip(
            (left, right), linguistics["source_group_words"], strict=True
        )
    ]
    enough = all(side["adequate"] for side in sides)
    reasons = []
    if not enough:
        reasons.append(
            "Each sample needs at least 30 usable words and 12 distinct words."
        )
    if measurements["scores"]["char_cosine"] is None:
        reasons.append("A sample has no usable 4-grams in the frozen vocabulary.")
    if any(caution.get("blocks_calibration") for caution in linguistics["cautions"]):
        reasons.append(
            "The samples share wording or an original. Calibration requires "
            "independent passages."
        )
    if artifact and any(
        len({doc["group_id"] for doc in side}) < len(side)
        for side in measurements["character_coverage"].values()
    ):
        reasons.append(
            "Calibration requires separate source groups within each bundle."
        )
    if artifact and max(len(left), len(right)) > 1 and not homogeneous_bundles:
        reasons.append(
            "Bundle calibration requires one topic and one genre within each side."
        )
    calibrated = probability_report(
        artifact,
        {} if reasons else measurements["scores"],
        population=population,
        language=language,
        genres=genres,
        lengths=tuple(side["words"] for side in sides),
        base_rate=base_rate,
        document_counts=(len(left), len(right)),
        independent_sources=independent_sources,
        embedding_identity=embedding.identity if embedding is not None else None,
    )
    if reasons:
        calibrated["reason"] = " ".join(reasons)
    return {
        "version": "pair-authorship-2",
        "left": sides[0],
        "right": sides[1],
        "measurements": measurements,
        "linguistics": linguistics,
        "corpus": corpus,
        "verification_model": {
            "version": artifact["version"],
            "features": artifact["model"]["features"],
            "validated": artifact["model"]["validated"],
        }
        if artifact
        else None,
        **calibrated,
        "adequate": enough and measurements["scores"]["char_cosine"] is not None,
    }


def selected_groups(parameters, source_ids):
    groups = [parameters.get(key) for key in ("group_a", "group_b")]
    if any(
        not isinstance(group, list)
        or not 1 <= len(group) <= MAX_BUNDLE_DOCS
        or any(not isinstance(key, str) for key in group)
        for group in groups
    ):
        raise ValidationError(
            f"Choose one to {MAX_BUNDLE_DOCS} originals for each sample."
        )
    ids = [key for group in groups for key in group]
    if len(ids) != len(set(ids)) or set(ids) != set(source_ids):
        raise ValidationError("Assign each selected original to exactly one sample.")
    return groups


def analyze_pair(sources, parameters):
    by_id = {source.id: source for source in sources}
    groups = selected_groups(parameters, by_id)
    prepared = {}
    for key, source in by_id.items():
        if source.kind not in ("text", "text-message") or source.derived_result_id:
            raise ValidationError("Choose retained original writing.")
        if len(source.text) > MAX_DOCUMENT_CHARS:
            raise ValidationError(
                f"Each original must have at most {MAX_DOCUMENT_CHARS:,} characters."
            )
        selected = _exclusion_spans(source, parameters | {"exclude_quotes": False})
        exclusions = [
            dict(start=start, end=end, reason=reason) for start, end, reason in selected
        ]
        prepared[key] = prepare_document(key, source.text, exclusions=exclusions)
    result = compare_documents(*[[prepared[key] for key in group] for group in groups])
    return output(
        "Pairwise authorship comparison",
        outcome="complete" if result["adequate"] else "insufficient",
    ) | {"pair_comparison": result}
