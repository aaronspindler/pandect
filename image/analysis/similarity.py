"""Compare a selected pair without building a case-wide image index."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Sum

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.evidence.queries import scoped_evidence
from core.parser_contract import MAX_BYTES
from core.parsers import read_source, run_parser


def validate_selection(case, selections):
    if len(selections) != 2 or any(
        entry["kind"] != "image" or entry.get("result_id") or entry.get("attachment_id")
        for entry in selections
    ):
        raise ValidationError(
            {"sources": "Choose two different original images to compare."}
        )
    ids = [entry.get("evidence_id") or entry["id"] for entry in selections]
    originals = scoped_evidence(case, "image").filter(pk__in=ids)
    size = originals.aggregate(total=Sum("byte_size", default=0))["total"]
    if size > min(MAX_BYTES, settings.PANDECT_ANALYSIS_MAX_BYTES):
        raise ValidationError(
            "The two images together exceed the comparison size limit.",
            code="source_material_limit",
        )


def _inconclusive_reason(parsed):
    count = parsed["consistent"]
    if count < 24 or count * 2 < parsed["pairs"]:
        return "Too few distinctive points line up reliably across both images."
    areas = [side["area"] for side in parsed["spread"]]
    if min(areas) < 2 or max(areas) < 16:
        return "Too little of the image matches. A shared banner can do this."
    if parsed.get("overlap", 0) < 95:
        return "Only part of each image overlaps after alignment."
    measured = parsed["measured_quarters"]
    if measured < 3 or measured + parsed["flat_quarters"] < 4:
        return "Too few areas have comparable detail across both images."
    if (parsed["agreement"] or 0) < 0.90 or (parsed["weakest_quarter"] or 0) < 0.80:
        return "Some areas lack matching detail. The layout may be common."
    return ""


def compare(sources, parameters):
    first, second = sources
    left, left_sha = read_source(first)
    right, right_sha = read_source(
        second, maximum=min(MAX_BYTES, settings.PANDECT_ANALYSIS_MAX_BYTES) - len(left)
    )
    parsed = run_parser(
        "image_similarity", left + right, options={"first_size": len(left)}
    )
    item = {
        "source_ids": [first.id, second.id],
        "anchors": [source.anchor() for source in sources],
        "values": {"Image 1 SHA-256": left_sha, "Image 2 SHA-256": right_sha},
    }
    if parsed["status"] == "unsupported":
        item["label"] = "Unsupported retained input"
        item["values"]["Reason"] = "Choose two JPEG or single-frame PNG images."
        return output(
            "Visual comparison unavailable.", items=[item], outcome="unsupported"
        )
    if parsed["status"] != "complete" or len(parsed["inputs"]) != 2:
        raise AnalysisError("invalid_result")

    values = item["values"]
    values["Software"] = parsed["version"]
    warnings = []
    for number, info in enumerate(parsed["inputs"], 1):
        values[f"Image {number}"] = info
        if info["Embedded images"] > 1:
            warnings.append(
                f"Image {number} contains {info['Embedded images']} pictures. "
                "The preview and visual check cover only the primary picture."
            )

    if left == right:
        item["label"] = "Exact byte match"
        summary = "Both originals contain identical file bytes."
        values["Reason"] = "The verified files match byte for byte."
    else:
        values.update(
            {
                "Perceptual hash distance (bits out of 64)": parsed["distance"],
                "Distinctive point pairs": parsed["pairs"],
                "Consistent point pairs": parsed["consistent"],
                "Overlap (% of smaller aligned image)": parsed.get("overlap"),
                "Aligned detail correlation": parsed.get("agreement"),
                "Quarters with measured detail": parsed.get("measured_quarters"),
                "Quarters with matching flat tones": parsed.get("flat_quarters"),
                "Lowest quarter detail correlation": parsed.get("weakest_quarter"),
                "Method": (
                    "Oriented grayscale previews up to 1,024 pixels. Up to "
                    "2,000 ORB features per image. The 64-bit DCT hash is "
                    "shown for reference only."
                ),
                "Candidate rule": (
                    "A fit using scale, rotation and translation must align "
                    "at least 24 pairs and half the distinctive pairs within "
                    "3 pixels. Their convex hull must cover at least 2% of "
                    "both images and 16% of one. At least 95% of one image "
                    "must overlap the other. Detail correlation must reach "
                    "0.90 overall and 0.80 in each quarter of the overlap. "
                    "One quarter may instead be flat with the same gray tone "
                    "in both images."
                ),
            }
        )
        for number, side in enumerate(parsed.get("spread", []), 1):
            values[f"Image {number} point coverage (%)"] = side["area"]
        reason = _inconclusive_reason(parsed)
        if reason:
            item["label"] = "Image comparison inconclusive"
            summary = "The files differ. Visual reuse remains unresolved."
            values["Reason"] = reason
        else:
            item["label"] = "Possible visual reuse"
            summary = "The files differ but share aligned detail."
            values["Reason"] = (
                f"The outlines enclose {parsed['consistent']} aligned point pairs. "
                "A shared template can match even when the text differs."
            )
            item["anchors"] = [
                source.anchor(region=side["region"], coordinate_space="oriented_image")
                for source, side in zip(sources, parsed["spread"], strict=True)
            ]
        warnings.append(
            "Similarity cannot establish origin, identity or alteration. "
            "Small crops and images with little detail can be missed."
        )
    return output(
        summary,
        items=[item],
        warnings=warnings,
        outcome="partial"
        if any(info["Embedded images"] > 1 for info in parsed["inputs"])
        else "complete",
    )
