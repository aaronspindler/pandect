"""Private context for investigator-selected words in retained text and messages."""

import json
import re
from hashlib import sha256
from itertools import batched

from django.core.exceptions import ValidationError
from django.db.models.functions import Length

from core.evidence.queries import active_at_cutoff, scoped_evidence
from text.models import WrittenAttribution

WORDING = (
    ("paraphrase", "Investigator paraphrase"),
    ("quote", "Direct quotation"),
    ("redacted", "Redacted passage"),
)
GAP = "[redacted]"
MAX_TEXT = 1_000_000
CONTEXT = 600
UNAVAILABLE = "Original wording is unavailable or has changed. Reopen the source."
AMBIGUOUS = (
    "These words occur more than once. Include more wording or enter the first "
    "character number. Each part after a redaction must be unambiguous."
)


def _original_offsets(body, ranges):
    """Restore the second character of each CRLF before a matched boundary."""
    breaks = re.finditer("\r\n", body)
    pair = next(breaks, None)
    extra = 0
    for span in ranges:
        for offset in span:
            while pair and pair.start() < offset + extra:
                extra += 1
                pair = next(breaks, None)
            yield offset + extra


def _ranges(original, excerpt, wording, first):
    """Find an exact, ordered match with nonempty gaps. Never guess an occurrence."""
    # A textarea cannot distinguish CRLF, LF and CR. Match in its representation.
    body = original.replace("\r\n", "\n").replace("\r", "\n")
    if first:
        # Both halves of a CRLF refer to the line break, never the word after it.
        first -= original.count("\r\n", 0, first)
    parts = excerpt.split(GAP)
    if wording == "redacted":
        if not 2 <= len(parts) <= 9 or not all(part.strip() for part in parts):
            raise ValidationError(
                "Mark up to eight gaps with [redacted] between exact words."
            )
    elif len(parts) != 1:
        raise ValidationError("Choose Redacted passage for a [redacted] gap.")
    ranges = []
    cursor = 0
    for index, part in enumerate(parts):
        if not index and first:
            start = first - 1 if body.startswith(part, first - 1) else -1
        else:
            start = body.find(part, cursor)
        if start < 0:
            raise ValidationError(
                "This excerpt does not match the selected original. Check spelling, "
                "punctuation, position and each omitted passage."
            )
        end = start + len(part)
        ranges.append((start, end))
        cursor = end + 1
    # The earliest and latest possible sequences must agree. A fixed start
    # disambiguates only the first fragment, never a later redaction boundary.
    stop = len(body)
    for index in reversed(range(len(parts))):
        start, _ = ranges[index]
        if (index or not first) and body.rfind(parts[index], 0, stop) != start:
            raise ValidationError(AMBIGUOUS)
        stop = start - 1
    if len(body) != len(original):
        ranges = list(batched(_original_offsets(original, ranges), 2, strict=True))
    if ranges[-1][1] - ranges[0][0] > 12_000:
        raise ValidationError("Choose a passage covering at most 12,000 characters.")
    return ranges


def _attribution(case, kind, item, start, end, through):
    if kind == "text-message":
        if through and item.sender.created_at > item.created_at:
            raise ValidationError(UNAVAILABLE)
        return [f"Recorded sender · {item.sender}"], []
    labels = [f"Reported source · {item.source}"] if item.source else []
    history = []
    authors = (
        WrittenAttribution.objects.filter(
            case=case,
            text_evidence=item,
            person__case=case,
            start__lt=end,
            end__gt=start,
        )
        .select_related("person")
        .order_by("start", "end")
    )
    for row in authors[:13]:
        if (
            len(history) == 12
            or (
                through
                and not max(item.created_at, row.person.created_at)
                <= row.created_at
                <= row.updated_at
                <= through
            )
            or row.source_sha256 != item.sha256
            or row.end > len(item.body)
            or row.text_sha256
            != sha256(item.body[row.start : row.end].encode()).hexdigest()
        ):
            raise ValidationError(
                "Check the source attributions or choose a shorter passage."
            )
        status = "confirmed" if row.confirmed else "unconfirmed"
        labels.append(
            f"Investigator attribution · {row.person} ({status}), "
            f"characters {row.start + 1}–{row.end}"
        )
        history.append((str(row.pk), row.updated_at.isoformat()))
    return labels or ["No speaker or attribution recorded"], history


def quotation_context(case, source, fields, *, through=None):
    """Rebuild context from the current authorized original. Store only its digest."""
    if fields["wording"] == "paraphrase":
        return None
    kind, key = source["ref"].split(":")
    if kind not in {"text", "text-message"}:
        raise ValidationError(
            "Direct wording requires a retained text or written message."
        )
    rows = active_at_cutoff(scoped_evidence(case, kind), kind, through)
    if kind == "text-message":
        rows = rows.select_related("sender")
    item = (
        rows.alias(size=Length("body"))
        .filter(pk=key, sha256=source["checksum"], size__lte=MAX_TEXT)
        .first()
    )
    if not item or not item.body:
        raise ValidationError(UNAVAILABLE)
    original = item.body.encode() if kind == "text" else item.original_bytes()
    if sha256(original).hexdigest() != item.sha256:
        raise ValidationError(UNAVAILABLE)
    ranges = _ranges(
        item.body,
        fields["excerpt"],
        fields["wording"],
        int(fields.get("quote_start") or 0),
    )
    start, end = ranges[0][0], ranges[-1][1]
    labels, history = _attribution(case, kind, item, start, end, through)
    identity = [source["ref"], source["version"], ranges, labels, history]
    digest = sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    pieces = []
    cursor = start
    for left, right in ranges:
        pieces.append(
            {
                "gap": item.body[cursor:left],
                "text": item.body[left:right],
                "first": left + 1,
                "last": right,
            }
        )
        cursor = right
    return {
        "digest": digest,
        "version": source["version"],
        "url": f"{source['url']}?passage={start}-{end}#cited-passage",
        "labels": labels,
        "pieces": pieces,
        "before": item.body[max(start - CONTEXT, 0) : start],
        "after": item.body[end : end + CONTEXT],
        "preceding": start,
        "following": len(item.body) - end,
        "clipped": start > CONTEXT or len(item.body) - end > CONTEXT,
    }
