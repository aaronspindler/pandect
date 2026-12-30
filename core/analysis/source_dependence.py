"""Local, direct comparisons of retained originals and selected text versions."""

from collections import Counter
from itertools import combinations
from math import comb

from django.core.exceptions import ValidationError

from core.analysis.sources import output
from core.evidence.types import CALL_KINDS, FILE_KINDS
from core.models import AnalysisResult
from text.analysis import passages
from text.analysis.claim_comparison import EXTRACTIONS
from text.analysis.deterministic import copied_text

MAX_ORIGINALS = 8
MIN_WORDS = 8


def validate_selection(sources):
    originals = {
        (source.kind, source.item.pk, getattr(source.attachment, "pk", None))
        for source in sources
    }
    if len(originals) != len(sources):
        raise ValidationError(
            "Choose one version of each original. An extraction includes the file."
        )
    versions = {
        str(pk): (method, status)
        for pk, method, status in AnalysisResult.objects.filter(
            case_id=sources[0].item.case_id,
            run__case_id=sources[0].item.case_id,
            pk__in=[s.derived_result_id for s in sources if s.derived_result_id],
        ).values_list("pk", "run__operation", "run__status")
    }
    if sum(len(source.text) for source in sources) > passages.MAX_CHARACTERS:
        raise ValidationError("Choose up to 100,000 characters of text in total.")
    eligible = set()
    for source in sources:
        if source.kind in CALL_KINDS and not source.attachment:
            raise ValidationError("Choose the call recording or supplied transcript.")
        method, status = versions.get(source.derived_result_id, (None, None))
        if source.derived_result_id and (
            method not in EXTRACTIONS.get(source.kind, ())
            or status not in {"partial", "complete"}
            or not source.text.strip()
        ):
            raise ValidationError("Choose an available text extraction or the file.")
        words = sum(1 for _ in passages.TOKEN.finditer(source.text))
        if words > passages.MAX_TOKENS:
            raise ValidationError(
                "Choose sources with up to 5,000 words or numbers each."
            )
        if words >= MIN_WORDS:
            eligible.add(source.id)
    return eligible, {pk for pk, (_, status) in versions.items() if status == "partial"}


def _file_digest(source):
    if source.attachment:
        return source.attachment.audio_sha256
    return source.item.sha256 if source.kind in FILE_KINDS else ""


def compare_sources(sources, parameters):
    """Keep every pair reviewable, including reports without a detectable match."""
    eligible, partial = validate_selection(sources)
    wording = copied_text(sources, {"minimum_words": MIN_WORDS}, compare_edits=True)
    matches = {tuple(item["source_ids"]): item for item in wording["items"]}
    counts = Counter(_file_digest(source) for source in sources)
    groups = [digest for digest, count in counts.items() if digest and count > 1]
    acquisitions = {
        source.id: {
            "source": source.item.source,
            "collected_at": source.item.collected_at.isoformat()
            if source.item.collected_at
            else None,
            "partial_extraction": source.derived_result_id in partial,
        }
        for source in sources
    }
    exact, shared, other = [], [], []
    byte_pairs = 0
    for left, right in combinations(sources, 2):
        keys = (left.id, right.id)
        match = matches.get(keys)
        first, second = _file_digest(left), _file_digest(right)
        values = {}
        if first and second:
            byte_pairs += 1
            if first == second:
                values["File group"] = (
                    f"Group {groups.index(first) + 1} · {counts[first]} originals"
                )
                values["File SHA-256"] = first
            else:
                values["File bytes"] = "Different checksums"
        else:
            values["File bytes"] = "No file comparison for this pair"
        if match:
            values["Wording"] = match["values"]["basis"]
            ratio = match["values"]["token_alignment_ratio"]
            values["Ordered token alignment"] = (
                f"<{passages.MIN_ALIGNMENT:.0%}"
                if ratio < passages.MIN_ALIGNMENT <= round(ratio, 4)
                else f"{ratio:.2%}"
            )
            values["Difference scope"] = match["difference_scope"]
            values["Literal differences"] = len(match["differences"])
        elif eligible.issuperset(keys):
            values["Wording"] = "No matching passage found"
        else:
            values["Wording"] = "Needs two texts of at least eight words or numbers"
        if first and first == second:
            label, group = "Matching file bytes", exact
        elif match:
            label, group = "Shared wording", shared
        else:
            label, group = "Origin unresolved", other
        group.append(
            {
                "label": label,
                "source_ids": list(keys),
                "anchors": match["anchors"]
                if match
                else [left.anchor(), right.anchor()],
                "values": values,
                "report_only": True,
                **({"differences": match["differences"]} if match else {}),
            }
        )
    warnings = [
        "Count matching files once. A quotation or common template can explain "
        "shared wording. A rejected link, missing match, chain or cycle never "
        "establishes independent support."
    ]
    if len(eligible) < len(sources):
        warnings.append(
            "Wording checks skip pairs without eight words or numbers in both texts. "
            "Choose a saved extraction to compare text in a file."
        )
    if partial:
        warnings.append(
            "Some extractions are partial. Check missing passages in the originals."
        )
    return output(
        f"Duplicate file groups ({len(groups)}) and shared passages ({len(matches)})",
        items=exact + shared + other,
        metrics={
            "Originals": len(sources),
            "File pairs compared": byte_pairs,
            "Wording pairs compared": wording["metrics"]["pairs_compared"],
            "Wording pairs skipped": comb(len(sources), 2)
            - wording["metrics"]["pairs_compared"],
            "Wording method": wording["metrics"]["method"],
            "Minimum words": MIN_WORDS,
        },
        warnings=warnings,
    ) | {"acquisitions": acquisitions}
