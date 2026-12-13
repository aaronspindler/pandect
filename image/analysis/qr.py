"""Read a selected exhibit label without opening or indexing its contents."""

from dataclasses import replace

from core.analysis.sources import output, source_item, unsupported_source
from core.parsers import read_source, run_parser
from image.analysis.qr_parser import MAX_REGIONS, MAX_SIDE
from text.analysis.deterministic import extract_entities


def _identifier_spans(source, text):
    """Offsets refer to the decoded string, never to the image or its filename."""
    matches = extract_entities([replace(source, extracted_text=text)], {})
    return [
        {
            "Type": item["label"],
            "Start": item["anchors"][0]["start"],
            "End": item["anchors"][0]["end"],
            "Method": item["values"]["method"],
        }
        for item in matches["items"]
        if item["label"]
        in {
            "Identifier candidate",
            "URL",
            "Email",
            "Domain candidate",
            "Phone candidate",
        }
    ]


def qr_codes(sources, parameters):
    (source,) = sources
    content, checksum = read_source(source)
    parsed = run_parser("qr_codes", content)
    if parsed["status"] == "unsupported":
        return output(
            "Choose a JPEG or single-frame PNG to check for QR codes.",
            items=[unsupported_source(source, parsed["reason"])],
            outcome="unsupported",
        )
    items, warnings = [], []
    if parsed["image_count"] > 1:
        warnings.append("Only the primary picture in this JPEG was checked.")
    if parsed["detected"] > MAX_REGIONS:
        warnings.append(
            f"Only {MAX_REGIONS} of {parsed['detected']} detected regions were checked."
        )
    readable = 0
    for number, region in enumerate(parsed["regions"], 1):
        raw = bytes.fromhex(region["hex"])
        values = {"Symbology": "QR Code"}
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        if not raw:
            values["Status"] = "Possible QR code. No value could be read."
        elif not text.strip() or not text.isprintable():
            values["Status"] = "Blank or unsupported text. Decoded bytes shown in hex."
            text = region["hex"]
        else:
            readable += 1
            if spans := _identifier_spans(source, text):
                values["Candidate spans in decoded text (zero-based, end excluded)"] = (
                    spans
                )
        items.append(
            source_item(
                source,
                f"QR code · region {number}",
                text=text,
                anchors=[
                    source.anchor(
                        region=region["region"],
                        coordinate_space="original_unoriented_pixels",
                    )
                ],
                values=values,
            )
        )
    result = output(
        f"Decoded text from {readable} of {len(items)} QR regions."
        if items
        else "No QR code detected. Small, damaged or blurred codes can be missed.",
        items=items,
        metrics={
            "Detection method": parsed["decoder"],
            "Preparation parser": parsed["version"],
            "Preparation": (
                "Original pixel orientation, transparency on white, "
                f"JPEG up to {MAX_SIDE} pixels, grayscale detection"
            ),
            "Input SHA-256": checksum,
            "Original pixel size": [parsed["width"], parsed["height"]],
            "Prepared pixel size": [
                parsed["prepared_width"],
                parsed["prepared_height"],
            ],
            "Prepared JPEG SHA-256": parsed["preview_sha256"],
            "Detected regions": parsed["detected"],
            "Region limit": MAX_REGIONS,
        },
        warnings=warnings,
        outcome="partial"
        if warnings or readable < len(items)
        else "complete"
        if items
        else "empty",
    )
    if items:
        result["artifacts"] = [
            {
                "source_id": source.id,
                "content_type": "image/jpeg",
                "data_base64": parsed["image"],
                "width": parsed["prepared_width"],
                "height": parsed["prepared_height"],
            }
        ]
    return result
