"""Bounded, transient image previews; retained originals are never modified."""

import base64

from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.parser_contract import valid_region
from core.parsers import MAX_BYTES, original_preview, read_source, run_parser


def marked_preview_region(url, region):
    """Position a normalized region over a preview in the same orientation."""
    if isinstance(region, tuple):
        region = list(region)
    if not valid_region(region):
        return None
    left, top, right, bottom = region
    return {
        "url": url,
        "x": left * 100,
        "y": top * 100,
        "width": (right - left) * 100,
        "height": (bottom - top) * 100,
    }


def image_preview(item, *, actor_id, thumbnail=False, orient=True):
    with original_preview(item, actor_id, "image"):
        content, _ = read_source(Source(str(item.pk), "image", item), maximum=MAX_BYTES)
        # The isolated OCR parser only prepares a JPEG in original pixel order.
        operation = "image_preview" if orient else "ocr"
        parsed = run_parser(operation, content, options={"thumbnail": thumbnail})
    if parsed["status"] != "complete":
        raise AnalysisError("unsupported_image_format")
    return base64.b64decode(parsed["image"], validate=True)
