"""Literal search over the current authorized records, independent of any provider."""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched
from time import monotonic
from types import SimpleNamespace
from uuid import UUID

from django.core import signing
from django.db.models import F, Func, Q, TextField, Value
from django.db.models.functions import Collate, Substr
from django.utils import timezone

from cases.models import CaseActivity
from cases.permissions import get_case_for_verified_user
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence_chat import corpus
from core.evidence_chat.search_scope import scope_rows
from core.models import ImportantNote

from . import annotations, material
from .cloudflare import HostedSearchError
from .sources import name

PAGE_SIZE = 30
SCAN_WINDOWS = 100_000
SCAN_SECONDS = 1.5
WINDOW = corpus.MAX_WINDOW


@dataclass
class Result:
    revision: str
    source_revision: str
    hits: list = field(default_factory=list)
    records: int = 0
    occurrences: int = 0
    missing: int = 0
    missing_extractions: int = 0
    failed_extractions: int = 0
    partial_extractions: int = 0
    stale: bool = False
    scanned: int = 0
    position: list | None = None
    cursor: str = ""

    @property
    def complete(self):
        return not (
            self.missing or self.partial_extractions or self.stale or self.cursor
        )


def source_revision(case, *, lock=False, body_only=False, notes_through=None):
    # Work also advances for searches and chat deliveries. A reader should not
    # invalidate its own count. Collection revisions cover bulk writes too.
    rows = CaseActivity.objects.filter(case=case)
    if lock:
        rows = rows.select_for_update(of=("self",))
    if body_only:
        return corpus.digest(str(rows.values_list("evidence", flat=True).get()))
    values = rows.values_list(
        "evidence",
        "findings",
        "images",
        "people",
        "vehicles",
        "search",
        "case__name",
        "case__description",
    ).get()
    # New annotations invalidate a current count, including a count of notes.
    # For access to its own notes, a saved reply can verify the earlier set.
    # Edits and removals always advance CaseActivity.search, even if an insert
    # would restore the number of notes.
    notes = ImportantNote.objects.filter(item__case=case)
    if notes_through is not None:
        notes = notes.filter(created_at__lte=notes_through)
    return corpus.digest(json.dumps([*values, notes.count()]))


def origin_label(locator):
    surface = locator.get("surface")
    if surface in annotations.TYPES:
        return annotations.TYPES[surface]
    if locator.get("origin") == "estimate":
        return "Geocoded position · Accuracy unknown"
    decision = locator.get("review", "")
    if locator.get("origin") == "ai" or (
        surface == "finding"
        and "origin" not in locator
        and locator.get("label", "").startswith("AI suggestion · ")
    ):
        if not decision:
            return "Unreviewed AI hypothesis"
        return f"AI suggestion · {decision.capitalize()}"
    label = {
        "original": "Original evidence",
        "attachment": "Supplied recording or transcript",
        "passage": "Extracted text",
        "finding": "Derived finding",
        "record": "Case record",
        "report": "Saved analysis",
        "trip": "Possible trip",
    }.get(surface, "Case material")
    return f"{label} · {decision.capitalize()}" if decision else label


def excerpt(found, start, text, size=360):
    """Keep the complete original span and mark omissions outside the excerpt."""
    window = found.locator.get("window_start", 0)
    begin = 0
    end = found.locator.get("length", window + len(found.text))
    body_end = found.locator.get("metadata_start", 0) - 1
    if start < body_end:
        end = body_end
    elif found.locator.get("surface") == "finding":
        # Include the field name, but keep unrelated decisions out of the quote.
        field_start = 0
        for left, right in found.literal_ranges:
            if left <= start < right:
                begin, end = field_start, right
                break
            field_start = right + 1
    # A case-folded match can have more source characters than the query.
    size = max(size, len(text))
    first = max(begin, window, start - min(80, size - len(text)))
    if first > max(begin, window) and not found.text[first - window - 1].isspace():
        boundary = found.text.find(" ", first - window, min(first + 18, start) - window)
        if boundary >= 0:
            first = window + boundary + 1
    last = min(end, window + len(found.text), first + size)
    return {
        "excerpt": found.text[first - window : last - window],
        "clipped_start": first > begin,
        "clipped_end": last < end,
        "offset": start - first,
        "match": text,
    }


def _word(char):
    return char.isalnum() or char == "_"


def spans(text, needle, *, match_case=False, whole_words=False):
    """Map overlapping hits in folded text back to original character boundaries."""
    if not needle:
        return
    folded = text if match_case else text.casefold()
    offsets = None
    if len(folded) != len(text):
        offsets = {}
        offset = 0
        for index, char in enumerate(text):
            offsets[offset] = index
            offset += len(char.casefold())
        offsets[offset] = len(text)
    position = folded.find(needle)
    while position >= 0:
        a, b = position, position + len(needle)
        if offsets is not None:
            a, b = offsets.get(a), offsets.get(b)
        if (
            a is not None
            and b is not None
            and not (
                whole_words
                and ((a and _word(text[a - 1])) or (b < len(text) and _word(text[b])))
            )
        ):
            yield a, b
        position = folded.find(needle, position + 1)


def fold(value):
    # Use the Unicode algorithm even on databases created with a libc locale.
    return Func(
        Collate(value, "pg_unicode_fast"), function="casefold", output_field=TextField()
    )


def _candidates(rows, kind, needle, body_only):
    """PostgreSQL narrows the large body tables. Verify every span in original text."""
    rows = rows.alias(search_body=fold("body"))
    match = Q(search_body__contains=needle)
    if body_only:
        return (
            rows.filter(match).annotate(
                search_details=Q(screenshot_context__isnull=False)
            )
            if kind == "text-message"
            else rows.filter(match)
        )
    # A clock, screenshot label or export row may be the hit. The exact matcher
    # below is authoritative, so keep ambiguous candidates for these fields.
    if re.fullmatch(r"[\d\s+:.t-]+", needle):
        return rows.annotate(search_details=Value(True))
    fields = [
        F(key)
        for key in (
            "title",
            "source",
            "source_url",
            "sha256",
            "description",
            "source_description",
        )
    ]
    details = Q(search_meta__contains=needle)
    if kind == "text-message":
        fields += [name("sender__"), name("recipient__")]
        fields += [
            F("communication_context__" + key)
            for key in (
                "raw_sender",
                "raw_recipient",
                "raw_timestamp",
                "timezone",
                "native_message_id",
                "native_thread_id",
                "reply_to_id",
            )
        ]
        if needle in "group chat":
            details |= Q(recipient_id__isnull=True)
        details |= Q(screenshot_context__isnull=False)
    metadata = Func(
        Value("\n"), *fields, function="concat_ws", output_field=TextField()
    )
    return (
        rows.alias(search_meta=fold(metadata))
        .annotate(search_details=details)
        .filter(match | details)
    )


def _rows(case, surface, kind, filters, through, body_only, needle):
    selected = filters.get("record_type")
    if body_only and (surface != "original" or kind not in ("text", "text-message")):
        return None
    if selected and surface != "passage":
        target = (
            surface if surface in (*annotations.TYPES, "finding", "report") else kind
        )
        if target != selected:
            return None
    qs = material.rows(case, surface, kind, through)
    if surface == "original" and kind == "text-message" and not body_only:
        if filters.get("start") or filters.get("end"):
            qs = qs.alias(
                search_date=material.message_search_date(case, through=through)
            )
            if start := filters.get("start"):
                qs = qs.filter(search_date__gte=start)
            if end := filters.get("end"):
                qs = qs.filter(search_date__lt=end)
    elif (
        surface == "passage"
        or surface in ("original", "attachment")
        and (filters.get("start") or filters.get("end"))
    ):
        qs = scope_rows(qs, case, surface, kind, filters, include_recordings=True)
    if surface == "original" and kind in ("text", "text-message"):
        qs = _candidates(qs, kind, needle, body_only)
    if surface == "passage":
        qs = qs.alias(search_passage=fold("text")).filter(
            search_passage__contains=needle
        )
    return qs.order_by("pk")


def _message_windows(
    case, qs, surface, kind, filters, through, step, initial, *, bounded
):
    # A count does not require a URL, a full object graph or even a sender
    # name for every body-only hit. Keep the same SQL access boundary and
    # Python matcher. Resolve all displayed messages in one additional query.
    values = qs.values_list("pk", Substr("body", 1, WINDOW + 1), "search_details")
    if bounded:
        values = values[:SCAN_WINDOWS]
    for batch in batched(values.iterator(chunk_size=512), 512, strict=False):
        detailed = {pk for pk, body, extra in batch if extra or len(body) > WINDOW}
        if initial:
            detailed.add(batch[0][0])
        windows = _materials(
            case,
            qs.filter(pk__in=detailed),
            surface,
            kind,
            filters,
            through,
            step,
            initial,
        )
        initial = 0
        for pk, body, _ in batch:
            if pk not in detailed:
                yield pk, body, 0
                continue
            for key, found, start in windows:
                if pk != key:
                    # An overlapping edit will invalidate the search revision.
                    yield pk, None, start
                    break
                yield pk, found, start
                if not found or start + WINDOW >= found.locator["length"]:
                    break


def _materials(case, qs, surface, kind, filters, through, step, initial):
    """Read each canonical field in bounded, overlapping windows."""
    if surface == "original":
        # Avoid one SELECT per message. A text body and its integrity digest
        # come from the same statement, including for imported conversations.
        source_rows = corpus.clipped(
            qs.defer(None), corpus.body_field(surface, kind), 0, WINDOW
        )
        for row in source_rows.iterator(chunk_size=100):
            pk = row.pk
            start, initial = initial, 0
            if start:
                row = corpus.clipped(
                    qs.defer(None).filter(pk=pk),
                    corpus.body_field(surface, kind),
                    start,
                    WINDOW,
                ).first()
                if row is None:
                    yield pk, None, start
                    continue
            while True:
                found = corpus.material(
                    case,
                    surface,
                    kind,
                    row,
                    False,
                    start,
                    WINDOW,
                    through=through,
                    literal=True,
                    hosted_metadata=True,
                    check_files=False,
                )
                if not found or not _active_dependencies(case, found, through, kind):
                    yield pk, None, start
                    break
                yield pk, found, start
                if start + WINDOW >= found.locator["length"]:
                    break
                start += step
                row = corpus.clipped(
                    qs.defer(None).filter(pk=row.pk),
                    corpus.body_field(surface, kind),
                    start,
                    WINDOW,
                ).first()
                if row is None:
                    yield pk, None, start
                    break
        return
    for pk in qs.values_list("pk", flat=True).iterator(chunk_size=128):
        source = SimpleNamespace(surface=surface, kind=kind, source_key=pk)
        start, initial = initial, 0
        while True:
            try:
                found = material.read(
                    case,
                    source,
                    start,
                    through=through,
                    filters=filters,
                    window=WINDOW,
                    local=True,
                )
            except HostedSearchError:
                yield pk, None, start
                break
            if not found:
                # Derived sources outside selected dates may not be eligible.
                missing = not filters and surface in ("passage", "attachment")
                yield pk, None if missing else False, start
                break
            yield pk, found, start
            if start + WINDOW >= found.locator["length"]:
                break
            start += step


def _active_dependencies(case, found, through, kind):
    # Imported documents are filtered in the main query. Other dependency
    # types (for example, screenshot clocks) need a separate check.
    for dep in found.locator.get("dependencies", ())[1:]:
        if dep["kind"] == "document":
            continue
        rows = scoped_evidence(case, dep["kind"]).filter(pk=dep["id"])
        if not active_at_cutoff(rows, dep["kind"], through).exists():
            return False
    return True


def _matched_ranges(found, start, needle, step, whole_words, match_case, body_only):
    loc = found.locator
    ranges = found.literal_ranges
    if body_only:
        ranges = [(0, max(0, loc["metadata_start"] - 1))]
    loc["window_start"] = start
    for first, end in ranges:
        left = max(0, first - start)
        right = min(len(found.text), end - start)
        if left >= right:
            continue
        for a, b in spans(
            found.text[left:right],
            needle,
            match_case=match_case,
            whole_words=whole_words,
        ):
            offset = left + a
            # Adjacent windows share one start to retain the word character
            # preceding a match. The earlier window owns that start.
            if start and offset == 0:
                continue
            if start + WINDOW < loc["length"] and offset > step:
                break
            yield found, start + offset, found.text[offset : left + b]


def _matches(
    case,
    query,
    filters,
    through,
    result,
    *,
    whole_words=False,
    match_case=False,
    body_only=False,
    surfaces=None,
    first_only=False,
    resume=None,
    bounded=False,
    source_keys=None,
    notes_through=None,
):
    needle = query if match_case else query.casefold()
    step = WINDOW - len(query.casefold()) - 2
    if not needle or step < 1 or "\x00" in needle:
        result.missing += 1
        return
    deadline = monotonic() + SCAN_SECONDS
    count = 0
    for phase, (surface, kind) in enumerate(material.surfaces()):
        if (
            resume
            and phase < resume[0]
            or surfaces is not None
            and surface not in surfaces
        ):
            continue
        qs = _rows(case, surface, kind, filters, through, body_only, query.casefold())
        if qs is None:
            continue
        if surface == "note" and notes_through is not None:
            qs = qs.filter(created_at__lte=notes_through)
        if source_keys is not None:
            qs = qs.filter(pk__in=source_keys.get(surface, {}).get(kind, ()))
        previous = None
        initial = 0
        if resume and phase == resume[0]:
            _, key, initial, previous = resume
            qs = qs.filter(pk__gte=key) if initial else qs.filter(pk__gt=key)
        else:
            missing, failed, partial = material.missing_files(
                qs, case, kind, surface, through
            )
            result.missing += missing
            result.missing_extractions += missing
            result.failed_extractions += failed
            result.partial_extractions += partial
        fast = not first_only and (surface, kind) == ("original", "text-message")
        args = case, qs, surface, kind, filters, through, step, initial
        windows = (
            _message_windows(*args, bounded=bounded) if fast else _materials(*args)
        )
        for pk, found, start in windows:
            count += 1
            if not start:
                result.scanned += 1
            more = 0
            if isinstance(found, str):
                if bounded and count == 1:
                    # A slow initial SELECT can use the whole budget. Allow
                    # 100 ms to drain cheap candidates before repeating it.
                    deadline = max(deadline, monotonic() + 0.1)
                for number, (a, b) in enumerate(
                    spans(found, needle, match_case=match_case, whole_words=whole_words)
                ):
                    if not number:
                        result.records += 1
                    result.occurrences += 1
                    yield phase, (pk, a, found[a:b])
            elif not found:
                if found is None:
                    result.missing += 1
            else:
                loc = found.locator
                # Extraction coverage is determined per file, even for misses.
                if not start and surface != "passage" and loc.get("gap"):
                    result.missing += 1
                if start + WINDOW < loc["length"]:
                    more = start + step
                if not first_only or previous != loc["key"]:
                    for hit in _matched_ranges(
                        found, start, needle, step, whole_words, match_case, body_only
                    ):
                        if previous != loc["key"]:
                            result.records += 1
                            previous = loc["key"]
                        result.occurrences += 1
                        yield phase, hit
                        if first_only:
                            break
            if bounded and (count >= SCAN_WINDOWS or monotonic() >= deadline):
                result.position = [phase, str(pk), more, previous if more else None]
                return


def _restore(case, through, filters, refs):
    # Keep text, user-supplied labels and URLs out of the signed continuation.
    # Load each prior page window once from the same authorized inventory.
    windows = {}
    for phase, pk, window, begin, length, version in refs:
        identity = phase, pk, window
        if identity not in windows:
            surface, kind = material.surfaces()[phase]
            source = SimpleNamespace(surface=surface, kind=kind, source_key=pk)
            found = material.read(
                case,
                source,
                window,
                through=through,
                filters=filters,
                window=WINDOW,
                local=True,
            )
            if not found or not found.locator["version"].startswith(version):
                raise signing.BadSignature
            found.locator["window_start"] = window
            windows[identity] = found
        found = windows[identity]
        yield found, begin, found.text[begin - window : begin - window + length]


def page_revision(
    case,
    actor,
    stamp,
    query,
    filters,
    *,
    whole_words=False,
    match_case=False,
    body_only=False,
):
    """Bind a saved search to the current reader and the original inventory stamp."""
    filters = {k: v for k, v in (filters or {}).items() if v}
    return corpus.digest(
        json.dumps(
            [
                str(case.pk),
                str(actor.pk),
                stamp,
                query,
                filters,
                whole_words,
                match_case,
                body_only,
            ],
            sort_keys=True,
            default=str,
        )
    )


def search(
    case,
    actor,
    query,
    *,
    filters=None,
    through=None,
    notes_through=None,
    whole_words=False,
    match_case=False,
    body_only=False,
    page=1,
    page_size=PAGE_SIZE,
    revision="",
    cursor=None,
):
    """Verify a stable revision around every batch, including a resumed page."""
    case = get_case_for_verified_user(actor.pk, case.pk)
    filters = {k: v for k, v in (filters or {}).items() if v}
    stamp = source_revision(case, body_only=body_only, notes_through=notes_through)
    token = page_revision(
        case,
        actor,
        stamp,
        query,
        filters,
        whole_words=whole_words,
        match_case=match_case,
        body_only=body_only,
    )
    if revision and token != revision:
        return Result(token, stamp, stale=True)
    result = Result(token, stamp)
    first = max(0, page - 1) * page_size
    resume, refs = None, []
    salt = f"case-search.v3.{token}.{page}.{page_size}.{through}.{notes_through}"
    if cursor:
        try:
            saved = signing.loads(cursor, salt=salt, max_age=3600)
            through = datetime.fromisoformat(saved["through"])
            resume, refs = saved["position"], saved["refs"]
            (
                result.records,
                result.occurrences,
                result.missing,
                result.scanned,
                result.missing_extractions,
                result.failed_extractions,
                result.partial_extractions,
            ) = saved["counts"]
            result.hits.extend(_restore(case, through, filters, refs))
        except signing.BadSignature:
            return Result(token, stamp, stale=True)
    through = through or timezone.now()
    messages = []
    for phase, hit in _matches(
        case,
        query,
        filters,
        through,
        result,
        whole_words=whole_words,
        match_case=match_case,
        body_only=body_only,
        notes_through=notes_through,
        resume=resume,
        bounded=cursor is not None,
    ):
        if first < result.occurrences <= first + page_size:
            found, begin, word = hit
            if isinstance(found, UUID):
                messages.append((len(result.hits), phase, found, begin, word))
                result.hits.append(None)
                continue
            result.hits.append(hit)
            loc = found.locator
            refs.append(
                [
                    phase,
                    loc["pk"],
                    loc["window_start"],
                    begin,
                    len(word),
                    loc["version"][:24],
                ]
            )
    if messages:
        qs = material.rows(case, "original", "text-message", through).filter(
            pk__in={m[2] for m in messages}
        )
        details = {
            str(pk): found
            for pk, found, start in _materials(
                case, qs, "original", "text-message", filters, through, WINDOW, 0
            )
            if not start
        }
        for index, phase, pk, begin, word in messages:
            found = details.get(str(pk))
            if not found or found.text[begin : begin + len(word)] != word:
                return Result(token, stamp, stale=True)
            found.locator["window_start"] = 0
            result.hits[index] = found, begin, word
            refs.insert(
                index,
                [phase, str(pk), 0, begin, len(word), found.locator["version"][:24]],
            )
    case = get_case_for_verified_user(actor.pk, case.pk)
    if source_revision(case, body_only=body_only, notes_through=notes_through) != stamp:
        return Result(token, stamp, stale=True)
    if result.position:
        result.cursor = signing.dumps(
            {
                "through": through.isoformat(),
                "position": result.position,
                "refs": refs,
                "counts": [
                    result.records,
                    result.occurrences,
                    result.missing,
                    result.scanned,
                    result.missing_extractions,
                    result.failed_extractions,
                    result.partial_extractions,
                ],
            },
            salt=salt,
            compress=True,
        )
    return result


def iter_hits(
    case,
    actor,
    query,
    *,
    filters=None,
    surfaces=None,
    source_keys=None,
    bounded=False,
    progress=None,
    body_only=False,
    match_case=False,
    whole_words=False,
):
    """Yield one hit per source and report a bounded scan's stop to list filters."""
    case = get_case_for_verified_user(actor.pk, case.pk)
    filters = {k: v for k, v in (filters or {}).items() if v}
    for _, hit in _matches(
        case,
        query,
        filters,
        timezone.now(),
        progress if progress is not None else Result("", ""),
        surfaces=surfaces,
        first_only=True,
        source_keys=source_keys,
        bounded=bounded,
        body_only=body_only,
        match_case=match_case,
        whole_words=whole_words,
    ):
        yield hit
    get_case_for_verified_user(actor.pk, case.pk)
