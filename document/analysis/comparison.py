"""Compare two retained native PDF text layers without inferring a revision order."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from os.path import commonprefix

from django.core.exceptions import ValidationError

from core.analysis.sources import output, source_item
from text.analysis import passages

MAX_PASSAGES = 250
MAX_TOKENS = 5_000
# Keep every passage within a page and a line of the retained extraction.
PASSAGE = re.compile(r"\S[^\r\n]*?(?:[.!?](?=\s|$)|(?=[\r\n]|$))")


def validate_selection(sources, results):
    if len(sources) != 2 or sources[0].item.pk == sources[1].item.pk:
        raise ValidationError("Choose text from two different PDFs.")
    for source in sources:
        result = results.get(source.derived_result_id)
        if (
            not result
            or result.run.operation != "native_text"
            or not source.text.strip()
        ):
            raise ValidationError("Choose saved native text from each PDF.")
        for page, segment in enumerate(source.segments, 1):
            entry = result.data["items"][segment["finding_index"]]
            values = entry.get("values", {})
            original_ids = entry["source_ids"]
            # Earlier native_text runs could include local OCR on scanned pages.
            if (
                values.get("Decoded format") != "PDF"
                or values.get("Method") != "Native text extraction"
                or values.get("Input SHA-256") != source.item.sha256
                or values.get("Page") != page
                or len(original_ids) != 1
                or segment["anchors"] != [{"source_id": original_ids[0], "page": page}]
            ):
                raise ValidationError(
                    "Run Extract document text on each PDF and choose native "
                    "text only. Older results can include OCR."
                )
    if sum(len(s.text) for s in sources) > passages.MAX_CHARACTERS:
        raise ValidationError(
            f"Choose PDFs with at most {passages.MAX_CHARACTERS:,} characters total.",
            code="source_material_limit",
        )


@dataclass(frozen=True)
class Passage:
    start: int
    text: str
    tokens: str

    def anchor(self, source):
        return source.anchor(start=self.start, end=self.start + len(self.text))


def _gap(source, segment):
    # Empty segments cannot intersect a text range. Retain the extraction
    # entry and original page without manufacturing a quotation.
    anchor = source.anchor(
        extraction_ranges=[
            {
                "finding_index": segment["finding_index"],
                "original_anchors": segment["anchors"],
                "start": 0,
                "end": segment["end"] - segment["start"],
            }
        ]
    )
    return source_item(source, "Page without native text", anchors=[anchor]) | {
        "report_only": True
    }


def matching_passages(item, source_map):
    """Reproduce saved citations and quoted text from the selected versions."""
    if not isinstance(item, dict) or len(source_map) != 2:
        return False
    label = item.get("label")
    if label == "Page without native text":
        return any(
            item == _gap(source, segment)
            for source in source_map.values()
            for segment in source.segments
            if not source.text[segment["start"] : segment["end"]].strip()
        )
    anchors = item.get("anchors")
    if (
        item.get("source_ids") != list(source_map)
        or not isinstance(anchors, list)
        or len(anchors) != 2
    ):
        return False
    quotes = []
    for source, anchor in zip(source_map.values(), anchors, strict=True):
        if not isinstance(anchor, dict):
            return False
        start, end = anchor.get("start"), anchor.get("end")
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= len(source.text)
            or anchor != source.anchor(start=start, end=end)
        ):
            return False
        quotes.append(source.text[start:end])
    return _quoted_text(label, *quotes) == item.get("values")


def _quoted_text(label, a, b):
    # A nearby match is linked for context only.
    if label == "Unmatched wording in A":
        return {"Text in A": a}
    if label == "Unmatched wording in B":
        return {"Text in B": b}
    return {"Text in A": a, "Text in B": b}


def _read(source, alphabet, gaps):
    rows = []
    for segment in source.segments:
        start, end = segment["start"], segment["end"]
        if not source.text[start:end].strip():
            gaps.append(_gap(source, segment))
        for match in PASSAGE.finditer(source.text, start, end):
            text = match.group().rstrip()
            tokens = passages.encode(passages.TOKEN.finditer(text), alphabet)
            rows.append(Passage(match.start(), text, tokens))
    return rows


def _matches(left, right):
    """Pair exact token sequences first. Abstain on competing edits."""
    positions = defaultdict(list)
    for j, row in enumerate(right):
        if row.tokens:
            positions[row.tokens].append(j)
    matched = {}
    for i, row in enumerate(left):
        if positions[row.tokens]:
            matched[i] = positions[row.tokens].pop(0)
    taken = set(matched.values())
    candidates = defaultdict(list)
    counts = Counter()
    for i, a in enumerate(left):
        if i in matched or not 5 <= len(a.tokens) <= 1_000:
            continue
        for j, b in enumerate(right):
            if j in taken or not 5 <= len(b.tokens) <= 1_000:
                continue
            if passages.alignment_ratio(a.tokens, b.tokens) >= 0.85:
                candidates[i].append(j)
                counts[j] += 1
    for i, options in candidates.items():
        if len(options) == 1 and counts[options[0]] == 1:
            matched[i] = options[0]
    return matched


def _comparison(sources, pair, label, *, routine=False):
    return {
        "label": label,
        "source_ids": [s.id for s in sources],
        "anchors": [row.anchor(s) for s, row in zip(sources, pair, strict=True)],
        "values": _quoted_text(label, pair[0].text, pair[1].text),
        "report_only": routine,
    }


def compare(sources, parameters):
    alphabet = {}
    gaps = []
    left, right = [_read(s, alphabet, gaps) for s in sources]
    if any(
        len(rows) > MAX_PASSAGES or sum(len(row.tokens) for row in rows) > MAX_TOKENS
        for rows in (left, right)
    ):
        return output(
            f"No comparison made. Choose PDFs with up to {MAX_PASSAGES} passages "
            f"and {MAX_TOKENS:,} words or numbers each.",
            outcome="insufficient",
        )

    matched = _matches(left, right)
    a_counts = Counter(row.tokens for row in left)
    b_counts = Counter(row.tokens for row in right)
    # Repeated wording can come from templates. Do not infer movement from
    # which occurrence happened to pair, or from a simple shift in page number.
    unique = {
        i: j
        for i, j in matched.items()
        if a_counts[left[i].tokens] == b_counts[right[j].tokens] == 1
    }
    moved = {
        i
        for i, j in unique.items()
        if any((i - k) * (j - other) < 0 for k, other in unique.items())
    }
    differences = []
    shared = []
    changed = 0
    for i, j in sorted(matched.items()):
        a, b = left[i], right[j]
        if a.text != b.text:
            label = "Possible wording change"
            changed += 1
        elif i in moved:
            label = "Reordered passage"
        elif i not in unique:
            label = "Repeated wording · possible template"
        else:
            label = "Shared wording"
        if i in moved and a.text != b.text:
            label += " · order differs"
        routine = a.text == b.text and i not in moved
        (shared if routine else differences).append(
            _comparison(sources, (a, b), label, routine=routine)
        )

    # The other citation is a nearby matched passage for orientation only.
    # Without any pair, there is no basis to infer additions or removals.
    if matched:
        for side, rows, other, links in (
            (0, left, right, matched),
            (1, right, left, {j: i for i, j in matched.items()}),
        ):
            for i, row in enumerate(rows):
                if i in links:
                    continue
                nearest = min(links, key=lambda index: (abs(index - i), index))
                reference = other[links[nearest]]
                pair = (reference, row) if side else (row, reference)
                differences.append(
                    _comparison(
                        sources,
                        pair,
                        "Unmatched wording in " + ("B" if side else "A"),
                    )
                )

    unpaired = len(left) + len(right) - 2 * len(matched)
    warnings = [
        "A and B are display labels. Dates and shared text establish neither "
        "revision order nor common authorship.",
        "Native text can omit images or follow a different order from the page. "
        "Unmatched wording can reflect additions, removals or extraction differences.",
    ]
    if gaps:
        warnings.append("Check pages without native text in the original PDFs.")
    summary = (
        f"{len(matched)} paired passage{'s' if len(matched) != 1 else ''} · "
        f"{changed} possibly changed · "
        f"{len(moved)} reordered · {unpaired} unmatched"
        if matched
        else "No passages could be paired. No additions or removals inferred."
    )
    if gaps:
        summary += (
            f" · {len(gaps)} page{'s' if len(gaps) != 1 else ''} without native text"
        )
    return output(
        summary,
        items=differences + gaps + shared,
        metrics={
            "Pages in A": len(sources[0].segments),
            "Pages in B": len(sources[1].segments),
            "Paired passages": len(matched),
            "Possible wording changes": changed,
            "Reordered passages": len(moved),
            "Unmatched in A": len(left) - len(matched),
            "Unmatched in B": len(right) - len(matched),
            "Pages without native text": len(gaps),
            "Matching rule": (
                "Match words and numbers within sentences or lines. "
                "For passages of 5–1,000 tokens, also consider a unique "
                "alignment of 85% or more. Repeated wording can come from templates."
            ),
        },
        warnings=warnings,
        outcome="partial" if gaps else "complete" if matched else "empty",
    )


def present(operation, items, formatter):
    """Show each quote beside its page, with its changed span highlighted."""
    for item in items:
        if len(item["sources"]) != 2:
            continue
        item["comparison_sources"] = True
        item["measurements"] = []
        quotes = []
        for side, source in zip("AB", item["sources"], strict=True):
            source["label"] = f"{side} · {source['label']}"
            if quote := item["values"].get(f"Text in {side}"):
                source["excerpt"] = quote
                quotes.append(quote)
            else:
                source["derived_label"] = "Nearby match for context only"
        if len(quotes) == 2 and quotes[0] != quotes[1]:
            # Mark one span from the first difference to the last in linear time.
            start = len(commonprefix(quotes))
            suffix = len(commonprefix([text[start:][::-1] for text in quotes]))
            for source, text in zip(item["sources"], quotes, strict=True):
                source["difference_start"] = start
                source["difference"] = text[start : len(text) - suffix]
    return [{"items": items}]
