"""Cursor browsing and bounded lookup of retained source choices."""

from collections import defaultdict
from functools import lru_cache
from itertools import islice

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import Case, Exists, F, OuterRef, Q, When
from django.http import Http404
from django.utils import timezone

from core.analysis.operations import get_operation
from core.analysis.source_selection import (
    accepted_reviews,
    selected_additions,
    selected_originals,
    selection_uuid,
)
from core.analysis.sources import selection
from core.evidence.queries import ranked_originals, scoped_evidence
from core.evidence.types import CALL_KINDS, KIND_LABELS
from core.models import AnalysisResult, AnalysisReview
from phone.models import CallEvidenceAttachment

SOURCE_PAGE_SIZE = 25
CALL_RECORDING_OPERATIONS = {"audio_metadata", "transcription", "recording_comparison"}
EXTRACTIONS_BY_KIND = {
    "document": ("native_text", "ocr"),
    "image": ("ocr", "plate_ocr"),
    "audio": ("transcription",),
    "phone-call": ("transcription",),
    "facetime": ("transcription",),
    "location": ("geocode_locations",),
    "person-location": ("geocode_locations",),
    "vehicle-location": ("geocode_locations",),
}


class SourceChoicePage(list):
    """A bounded cursor page; the heterogeneous choice stream has no total count."""

    def __init__(self, choices, *, number, previous, next_page, cursor=""):
        super().__init__(choices)
        self.number = number
        self.before = self[0][0] if self else cursor
        self.after = self[-1][0] if self else cursor
        self.previous = previous
        self.next = next_page

    def has_previous(self):
        return self.previous

    def has_next(self):
        return self.next

    def has_other_pages(self):
        return self.previous or self.next


def _after(queryset, item, *, descending=False, reverse=False, inclusive=False):
    """Seek the existing (created_at, UUID) order without scanning its prefix."""
    date_lookup = "lt" if descending != reverse else "gt"
    id_lookup = ("lt" if reverse else "gt") + ("e" if inclusive else "")
    return queryset.filter(
        Q(**{f"created_at__{date_lookup}": item.created_at})
        | Q(created_at=item.created_at, **{f"pk__{id_lookup}": item.pk})
    )


def _extractions(case, methods):
    return (
        AnalysisResult.objects.filter(
            case=case,
            run__case=case,
            run__status__in=("complete", "partial"),
            run__operation__in=methods,
        )
        .select_related("run")
        .only("id", "created_at", "case_id", "run__id", "run__operation", "run__inputs")
    )


def _accepted_candidates(result, accepted=None):
    """Index one result in finding order. A lookup can cover several originals."""
    if accepted is None:
        accepted = accepted_reviews(result.case_id, [result.pk])
        data = result.data
    elif accepted:
        data = result.geocode_data
    else:
        return {}
    by_source = defaultdict(list)
    for index, candidate in enumerate(data.get("items", [])):
        if (str(result.pk), index) not in accepted:
            continue
        if candidate.get("values", {}).get("latitude") is None:
            continue
        for source_id in dict.fromkeys(candidate.get("source_ids", [])):
            by_source[source_id].append((index, candidate))
    return by_source


def _result_choices(result, originals, candidates):
    method = get_operation(result.run.operation).label
    stamp = timezone.localtime(result.created_at)
    estimates = (
        candidates(result) if result.run.operation == "geocode_locations" else None
    )
    for source in result.run.inputs:
        kind = source.get("kind")
        key = source.get("evidence_id")
        if (kind, key) not in originals:
            continue
        caption = originals[kind, key]
        attachment = source.get("attachment_id") or "-"
        prefix = f"{kind}:{key}:{attachment}:{result.pk}"
        label = f"{caption} · {method} · {stamp:%d %b %Y %H:%M %Z}"
        if result.run.operation == "transcription":
            recording = f" · Recording {attachment[:8]}" if attachment != "-" else ""
            label = (
                f"{caption}{recording} · Transcript {result.pk.hex[:8]} "
                f"· {stamp:%d %b %Y %H:%M:%S %Z}"
            )
        if estimates is None:
            yield prefix, label
            continue
        for index, candidate in estimates.get(source["id"], ()):
            address = candidate["values"].get("address", "")
            yield (
                f"{prefix}:{index}",
                f"{label} · Address estimate · {candidate['label']} · {address}",
            )


def _addition_label(addition, audio):
    if audio or (audio is None and addition.original_filename):
        return addition.original_filename
    stamp = timezone.localtime(addition.created_at)
    return f"Supplied transcript {stamp:%d %b %Y %H:%M %Z}"


def _addition_choices(case, item, kind, caption, audio, cursor, reverse):
    additions = item.attachments.filter(case=case).only(
        "id", "created_at", "original_filename"
    )
    if audio is not None:
        additions = additions.exclude(**{"file" if audio else "transcript": ""})
    if cursor:
        try:
            addition = additions.get(pk=cursor[2])
        except ValueError, ValidationError, ObjectDoesNotExist:
            raise Http404("Source page not found.") from None
        additions = _after(additions, addition, reverse=reverse)
    ordering = ("-created_at", "-pk") if reverse else ("created_at", "pk")
    for addition in additions.order_by(*ordering).iterator(chunk_size=25):
        reference = f" · Recording {addition.pk.hex[:8]}" if audio else ""
        yield (
            f"{kind}:{item.pk}:{addition.pk}",
            f"{caption} · {_addition_label(addition, audio)}{reference}",
        )


def _extraction_choices(
    case, item, kind, caption, methods, cursor, reverse, candidates
):
    results = _extractions(case, methods).filter(
        run__inputs__contains=[{"kind": kind, "evidence_id": str(item.pk)}]
    )
    if methods == ("geocode_locations",):
        newer = AnalysisReview.objects.filter(
            case=case,
            result_id=OuterRef("result_id"),
            item_index=OuterRef("item_index"),
        ).filter(
            Q(created_at__gt=OuterRef("created_at"))
            | Q(created_at=OuterRef("created_at"), pk__lt=OuterRef("pk"))
        )
        accepted = AnalysisReview.objects.filter(
            case=case,
            result_id=OuterRef("pk"),
            item_index__isnull=False,
            decision="accepted",
        ).filter(~Exists(newer))
        results = results.filter(Exists(accepted))
    cursor_result = None
    if cursor:
        try:
            cursor_result = results.get(pk=cursor[3])
        except ValueError, ValidationError, ObjectDoesNotExist:
            raise Http404("Source page not found.") from None
        results = _after(
            results,
            cursor_result,
            descending=True,
            reverse=reverse,
            inclusive=True,
        )
    results = (
        results.order_by("created_at", "-pk")
        if reverse
        else results.order_by("-created_at", "pk")
    )
    for result in results.iterator(chunk_size=1):
        choices = list(
            _result_choices(result, {(kind, str(item.pk)): caption}, candidates)
        )
        if cursor_result is not None and result.pk == cursor_result.pk:
            try:
                position = [token for token, _ in choices].index(":".join(cursor))
            except ValueError:
                raise Http404("Source page not found.") from None
            choices = choices[:position] if reverse else choices[position + 1 :]
        yield from reversed(choices) if reverse else choices


def _source_choices(
    case,
    operation,
    query="",
    *,
    evidence=None,
    cursor="",
    reverse=False,
    matched=None,
    extractions_by_kind=EXTRACTIONS_BY_KIND,
):
    """Seek originals, additions and exact extraction versions in either direction."""
    kinds = list(get_operation(operation).kinds)
    focused = parts = None
    if cursor:
        try:
            parts = cursor.split(":")
            if len(cursor) > 500 or not 2 <= len(parts) <= 5 or parts[0] not in kinds:
                raise ValueError
            focused = (
                scoped_evidence(case, parts[0])
                .only("id", "created_at")
                .get(pk=parts[1])
            )
            if evidence is not None and (
                parts[0] != evidence[0] or focused.pk != evidence[1].pk
            ):
                raise ValueError
        except ValueError, ValidationError, ObjectDoesNotExist:
            raise Http404("Source page not found.") from None
    # Adjacent originals can cite the same geocode result. Keep only the last one.
    candidates = lru_cache(maxsize=1)(_accepted_candidates)
    querysets = {}
    for kind in reversed(kinds) if reverse else kinds:
        if evidence is not None and kind != evidence[0]:
            continue
        if parts and (
            (kinds.index(kind) > kinds.index(parts[0]))
            if reverse
            else (kinds.index(kind) < kinds.index(parts[0]))
        ):
            continue
        queryset = (
            scoped_evidence(case, kind)
            .filter(is_archived=False)
            .only("id", "title", "created_at")
        )
        if operation == "event_notices":
            queryset = queryset.filter(publiccapture__case=case)
        if operation in {"travel_history", "email_references"}:
            queryset = queryset.filter(original_filename__iendswith=".eml")
        if evidence is not None:
            queryset = queryset.filter(pk=evidence[1].pk)
        if query:
            if matched is None:
                return
            if matched.index is None:
                queryset = queryset.filter(pk__in=matched.evidence.get(kind, ()))
            if kind in matched.deferred and (
                kind in CALL_KINDS or kind in extractions_by_kind
            ):
                queryset = queryset.annotate(
                    matched_original=Q(pk__in=matched.deferred[kind])
                )
        if kind in CALL_KINDS and operation in CALL_RECORDING_OPERATIONS:
            parent = "phone_call" if kind == "phone-call" else "facetime"
            audio = CallEvidenceAttachment.objects.filter(
                case=case, **{f"{parent}_id": OuterRef("pk")}
            ).exclude(file="")
            queryset = queryset.filter(Exists(audio))
        if parts and kind == parts[0]:
            queryset = _after(
                queryset, focused, descending=True, reverse=reverse, inclusive=True
            )
        queryset = (
            queryset.order_by("created_at", "-pk")
            if reverse
            else queryset.order_by("-created_at", "pk")
        )
        querysets[kind] = queryset
    if matched is not None and matched.index is not None:
        items = ranked_originals(querysets, matched.excerpts)
    else:
        items = (
            (kind, item)
            for kind, queryset in querysets.items()
            for item in queryset.iterator(chunk_size=25)
        )
    for kind, item in items:
        at_cursor = parts is not None and kind == parts[0] and item.pk == focused.pk
        cursor_phase = (
            (2 if len(parts) >= 4 else 1 if len(parts) == 3 else 0)
            if at_cursor
            else None
        )
        caption = f"{KIND_LABELS[kind]} · {item.title}"
        original = f"{kind}:{item.pk}"
        # A direct hit on the original can offer its compatible versions
        # as context. A version-only hit can never offer its siblings.
        versions = None
        if query and not (
            getattr(item, "matched_original", False) or matched.match(original)
        ):
            versions = matched.source_hits.get((kind, str(item.pk)), {})
        for phase in (2, 1, 0) if reverse else (0, 1, 2):
            if cursor_phase is not None and (
                (phase > cursor_phase) if reverse else (phase < cursor_phase)
            ):
                continue
            seek = at_cursor and phase == cursor_phase
            if phase == 0:
                if (
                    not (kind in CALL_KINDS and operation in CALL_RECORDING_OPERATIONS)
                    and not seek
                    and not versions
                ):
                    yield original, caption
                continue
            if versions == {}:
                # A note or finding cites this parent, with no typed hit.
                continue
            if phase == 1 and kind in CALL_KINDS:
                choices = _addition_choices(
                    case,
                    item,
                    kind,
                    caption,
                    None
                    if operation == "source_dependence"
                    else operation in CALL_RECORDING_OPERATIONS,
                    parts if seek else None,
                    reverse,
                )
            elif phase == 2 and kind in extractions_by_kind:
                choices = _extraction_choices(
                    case,
                    item,
                    kind,
                    caption,
                    extractions_by_kind[kind],
                    parts if seek else None,
                    reverse,
                    candidates,
                )
            else:
                continue
            for token, label in choices:
                if versions is None or token in versions:
                    yield token, label


def _retained_labels(case, operation, tokens, evidence, extractions_by_kind):
    """Resolve exact off-page tokens directly, independently of the current search."""
    kinds = get_operation(operation).kinds
    wanted = []
    for token in tokens:
        if len(token) > 500 or not 1 <= token.count(":") <= 4:
            continue
        try:
            entry = selection(token)
            if entry["kind"] not in kinds:
                continue
            for field in ("id", "attachment_id", "result_id"):
                if field in entry and selection_uuid(entry[field]) != entry[field]:
                    raise ValueError
        except ValueError, ValidationError:
            continue
        if evidence is None or (entry["kind"], entry["id"]) == (
            evidence[0],
            str(evidence[1].pk),
        ):
            wanted.append(entry)

    if operation == "event_notices":
        return {
            f"text:{pk}": f"{KIND_LABELS['text']} · {title}"
            for pk, title in scoped_evidence(case, "text")
            .filter(
                pk__in=[entry["id"] for entry in wanted],
                publiccapture__case=case,
                is_archived=False,
            )
            .values_list("pk", "title")
        }
    if operation == "travel_history":
        return {
            f"document:{pk}": f"{KIND_LABELS['document']} · {title}"
            for pk, title in scoped_evidence(case, "document")
            .filter(
                pk__in=[entry["id"] for entry in wanted],
                original_filename__iendswith=".eml",
                is_archived=False,
            )
            .values_list("pk", "title")
        }
    captions = {
        (kind, key): f"{KIND_LABELS[kind]} · {item.title}"
        for (kind, key), item in selected_originals(case, wanted).items()
        if not item.is_archived
    }
    audio = (
        None
        if operation == "source_dependence"
        else operation in CALL_RECORDING_OPERATIONS
    )
    labels = {
        f"{kind}:{key}": caption
        for (kind, key), caption in captions.items()
        if not (audio and kind in CALL_KINDS)
    }
    additions = selected_additions(
        case, (x for x in wanted if not x.get("result_id")), audio=audio
    )
    for (kind, key, attachment), item in additions.items():
        if (kind, key) in captions:
            reference = f" · Recording {attachment[:8]}" if audio else ""
            labels[f"{kind}:{key}:{attachment}"] = (
                f"{captions[kind, key]} · {_addition_label(item, audio)}{reference}"
            )
    versions = defaultdict(dict)
    review_keys = set()
    for entry in wanted:
        original = entry["kind"], entry["id"]
        if (version := entry.get("result_id")) and original in captions:
            versions[version][original] = captions[original]
            if "geocode_candidate" in entry:
                review_keys.add((version, entry["geocode_candidate"]))
    if versions and extractions_by_kind:
        accepted = accepted_reviews(case, versions, review_keys) if review_keys else {}
        methods = {op for ops in extractions_by_kind.values() for op in ops}
        results = _extractions(case, methods).filter(pk__in=versions)
        if accepted:
            results = results.annotate(
                geocode_data=Case(
                    When(run__operation="geocode_locations", then=F("data"))
                )
            )

        def candidates(result):
            return _accepted_candidates(result, accepted)

        for result in results.iterator(chunk_size=1):
            allowed = {
                key: caption
                for key, caption in versions[str(result.pk)].items()
                if result.run.operation in extractions_by_kind.get(key[0], ())
            }
            for token, label in _result_choices(result, allowed, candidates):
                if token in tokens:
                    labels[token] = label
    return labels


def source_choices(
    case,
    operation,
    query="",
    *,
    evidence=None,
    page=1,
    selected=(),
    matched=None,
    cursor="",
    reverse=False,
    extractions_by_kind=EXTRACTIONS_BY_KIND,
):
    if operation in {
        "droid_report",
        "native_text",
        "email_references",
        "exhibit_inventory",
        "plate_ocr",
        "qr_codes",
        "travel_history",
        "image_similarity",
        "email_attachments",
        "audio_metadata",
        "bagit_receipt",
        "transcription",
    }:
        extractions_by_kind = {}
    elif operation == "document_comparison":
        extractions_by_kind = {"document": ("native_text",)}
    choices = list(
        islice(
            _source_choices(
                case,
                operation,
                query,
                matched=matched,
                evidence=evidence,
                cursor=cursor,
                reverse=reverse,
                extractions_by_kind=extractions_by_kind,
            ),
            SOURCE_PAGE_SIZE + 1,
        )
    )
    has_more = len(choices) > SOURCE_PAGE_SIZE
    choices = choices[:SOURCE_PAGE_SIZE]
    if reverse:
        choices.reverse()
    try:
        number = max(1, int(page))
    except TypeError, ValueError:
        number = 1
    page_obj = SourceChoicePage(
        choices,
        number=number,
        previous=has_more if reverse else bool(cursor),
        next_page=bool(cursor) if reverse else has_more,
        cursor=cursor,
    )
    available = dict(choices)
    missing = set(selected).difference(available)
    if missing:
        available.update(
            _retained_labels(case, operation, missing, evidence, extractions_by_kind)
        )
    page_obj.retained = [
        (key, available[key]) for key in dict.fromkeys(selected) if key in available
    ]
    return page_obj
