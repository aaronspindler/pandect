"""Versioned, inspectable case evidence for chat. Callers authorize the case first."""

import hashlib
import json
import re
from dataclasses import dataclass
from itertools import batched, chain
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Case, CharField, Exists, F, OuterRef, Q, Value, When
from django.db.models.expressions import RawSQL
from django.db.models.functions import Length, Substr
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from core.analysis.catalogue import finding_queryset, raw_finding_item
from core.analysis.errors import AnalysisError
from core.analysis.important import has_available_citations
from core.analysis.measurement_values import MAX_DEPTH, measurement_key
from core.analysis.navigation import retained_finding_url
from core.analysis.passages import needs_passage_content
from core.analysis.projection import is_ai_suggestion
from core.analysis.published import PASSAGE_OPERATIONS, successful_results
from core.analysis.source_limits import payload_bytes
from core.analysis.source_resolution import SourceResolutionCache, resolve_inputs
from core.case_search.retained import (
    passage_identity,
    resolved_source_identity,
    retained_passages,
)
from core.evidence.queries import (
    IMPORT_DOCUMENT,
    active_at_cutoff,
    scoped_evidence,
    text_sha256,
)
from core.evidence.source_clocks import (
    DATE_ONLY_MESSAGE_PATTERN,
    message_event_time,
    reported_message_day,
)
from core.evidence.types import (
    CALL_KINDS,
    COMMUNICATION_KINDS,
    FILE_KINDS,
    KIND_LABELS,
    KINDS,
)
from core.models import AnalysisFinding, AnalysisFindingSource, AnalysisReview
from core.storage import original_exists, private_file
from phone.conversations import message_url
from phone.models import (
    CallEvidenceAttachment,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
)
from phone.presentation import (
    call_party_labels,
    message_destination,
    message_time_label,
)
from text.analysis.synthesis import finding_text
from ui.navigation import call_attachment_url

MAX_WINDOW = 8192
RELATIONS = {
    **dict.fromkeys(COMMUNICATION_KINDS, ("sender", "recipient")),
    **dict.fromkeys(CALL_KINDS, ("sender", "recipient", "import_row__batch")),
    "text-message": (
        "sender",
        "recipient",
        "communication_context__source_document",
        "screenshot_context",
    ),
    "person-location": ("person",),
    "vehicle-location": ("vehicle", "import_batch__document"),
}


def surfaces():
    yield from (("original", kind) for kind in KINDS)
    yield from (("attachment", kind) for kind in CALL_KINDS)
    yield "passage", ""
    yield "finding", ""


def body_field(surface, kind):
    if surface == "original" and kind in ("text", "text-message"):
        return "body"
    return {"attachment": "transcript", "passage": "text"}.get(surface)


def _restored_sources(case, after, through):
    restored = Q(pk__in=[])
    for kind in KINDS:
        originals = scoped_evidence(case, kind).filter(
            is_archived=False, archive_changed_at__gt=after
        )
        if through:
            originals = originals.filter(archive_changed_at__lte=through)
        restored |= Q(kind=kind, evidence_id__in=originals.values("pk"))
    return restored


def rows(
    case,
    surface,
    kind,
    include_archived,
    through=None,
    *,
    retained=False,
    after=None,
    include_run_details=False,
    approved_run=None,
):
    """Use current results for searches and pinned versions for saved citations."""
    if surface in ("original", "attachment"):
        originals = scoped_evidence(case, kind)
        if not include_archived:
            originals = active_at_cutoff(originals, kind, through)
        elif through:
            originals = originals.filter(created_at__lte=through)
        if surface == "attachment":
            parent = "phone_call" if kind == "phone-call" else "facetime"
            qs = CallEvidenceAttachment.objects.filter(
                case=case, **{f"{parent}__in": originals}
            ).select_related(parent)
        else:
            qs = originals.defer("description", "source_description")
            if related := RELATIONS.get(kind):
                qs = qs.select_related(*related)
            if kind in CALL_KINDS:
                qs = qs.defer(
                    "import_row__batch__selection", "import_row__overlap_candidates"
                )
        date_field = "created_at"
    else:
        if surface == "passage":
            qs = retained_passages(case).filter(
                result__run__operation__in=PASSAGE_OPERATIONS, text__regex=r"\S"
            )
        else:
            qs = (
                finding_queryset(
                    case,
                    {"history": "all"} if retained else {},
                    include_run_details=include_run_details,
                    include_search_details=True,
                    through=through,
                )
                .exclude(
                    result__run__operation__in=("evidence_chat", "image_similarity")
                )
                .exclude(
                    Q(result__run__operation="narrative_relationships")
                    & ~Q(catalogue_visibility="report_detail")
                )
                .exclude(
                    Exists(
                        retained_passages(case).filter(
                            result_id=OuterRef("result_id"),
                            item_index=OuterRef("item_index"),
                        )
                    )
                )
                .annotate(canonical_item=raw_finding_item())
            )
        qs = qs.select_related("result__run").defer(
            "result__data", "result__provenance"
        )
        date_field = "result__created_at"
    if through:
        eligible = Q(**{date_field + "__lte": through})
        if surface == "passage" and approved_run:
            # An approved extraction admits only this result after the cutoff.
            # Its contributing originals still use the question's cutoff.
            eligible |= Q(result__run_id=approved_run)
        qs = qs.filter(eligible)
    if after:
        added = Q(**{date_field + "__gt": after})
        if surface in ("original", "attachment"):
            prefix = "" if surface == "original" else parent + "__"
            restored = Q(**{prefix + "archive_changed_at__gt": after})
            if through:
                restored &= Q(**{prefix + "archive_changed_at__lte": through})
            added |= restored
        else:
            restored = _restored_sources(case, after, through)
            # A previously published result becomes available again when
            # its original is restored. Keep this set in PostgreSQL.
            restored_results = (
                AnalysisFindingSource.objects.filter(restored, case=case)
                .order_by()
                .values("finding__result_id")
            )
            added |= Q(result_id__in=restored_results)
            if surface == "passage":
                added |= restored
        qs = qs.filter(added)
    return qs.order_by("pk")


def clipped(queryset, field, start=0, size=0, *, review=False, verified_body=None):
    """Read the digest, length, and bounded excerpt in the same SQL snapshot."""
    if not field:
        return queryset
    digest = text_sha256(field)
    length = Length(field)
    if review:
        # The evidence triggers advance this revision on any INSERT, UPDATE,
        # or DELETE of these body tables, including bulk and direct SQL edits.
        # Match the stamp in the same statement that reads the current excerpt.
        queryset = queryset.annotate(body_revision=F("case__activity__evidence"))
        if (
            isinstance(verified_body, dict)
            and type(verified_body.get("revision")) is int
            and isinstance(verified_body.get("digest"), str)
            and type(verified_body.get("length")) is int
        ):
            revision = verified_body["revision"]
            digest = Case(
                When(body_revision=revision, then=Value(verified_body["digest"])),
                default=digest,
                output_field=CharField(),
            )
            length = Case(
                When(body_revision=revision, then=Value(verified_body["length"])),
                default=length,
            )
    if queryset.model is KINDS["text-message"]:
        # Keep full message bodies out of result rows even for marked forwards.
        queryset = queryset.annotate(wording_prefix=Substr(field, 1, 512))
    queryset = queryset.defer(field).annotate(body_length=length, body_digest=digest)
    if size:
        queryset = queryset.annotate(body_window=Substr(field, start + 1, size))
    return queryset


def dependency(kind, key):
    return {"kind": kind, "id": str(key)}


def original_keys(locator):
    """Original evidence identities represented by this excerpt, for provenance."""
    if locator["evidence_id"]:
        return {locator["record_key"]}
    if "cited_originals" in locator:
        return set(locator["cited_originals"])
    return {f"{dep['kind']}:{dep['id']}" for dep in locator["dependencies"]}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def lines(fields, *, value_ranges=None):
    rendered = []
    offset = 0
    for name, value in fields:
        if value is None or value == "":
            continue
        prefix = f"{name}: "
        line = f"{prefix}{value}"
        if value_ranges is not None and name != "Type":
            value_ranges.append((offset + len(prefix), offset + len(line)))
        rendered.append(line)
        offset += len(line) + 1  # Newline separating the fields.
    return "\n".join(rendered)


def _value_fields(label, value, *, analysis=False, depth=0):
    """Keep individual values searchable without JSON escaping or punctuation."""
    if isinstance(value, dict):
        entries = sorted(value.items())
    elif isinstance(value, list):
        entries = enumerate(value, 1)
    else:
        if analysis and isinstance(value, bool):
            value = "Yes" if value else "No"
        yield label, value
        return
    if depth >= MAX_DEPTH:
        return
    for key, child in entries:
        if analysis and measurement_key(key) is None:
            continue
        yield from _value_fields(
            f"{label} · {key}", child, analysis=analysis, depth=depth + 1
        )


def screenshot_regions(case, message_id, through=None):
    regions = ScreenshotMessageSource.objects.filter(
        case=case,
        message_id=message_id,
        image__case=case,
        source_sha256=F("image__sha256"),
    )
    if through:
        regions = regions.filter(
            image__in=active_at_cutoff(scoped_evidence(case, "image"), "image", through)
        )
    return regions


def _screenshot_clock(case, kind, key, checksum, through):
    clock = scoped_evidence(case, kind).filter(pk=key, sha256=checksum)
    return active_at_cutoff(clock, kind, through) if through else clock


def original_metadata(
    item,
    kind,
    *,
    value_ranges=None,
    hosted_metadata=False,
    legacy_text=False,
    active_through=None,
):
    fields = [
        ("Type", KIND_LABELS[kind]),
        ("Title", item.title),
        ("Source", item.source),
        ("Source URL", item.source_url),
        ("Collected", item.collected_at),
    ]
    if hosted_metadata:
        fields.extend(
            (
                ("SHA-256", item.sha256),
                ("Source description", item.source_description),
                ("Investigator description", item.description),
            )
        )
    deps = [dependency(kind, item.pk)]
    detail = ""
    if kind in COMMUNICATION_KINDS:
        sender, recipient = (
            call_party_labels(item, reported_only=True)
            if kind in CALL_KINDS
            else (str(item.sender), message_destination(item))
        )
        fields.extend(
            (
                ("Reported sender", sender),
                (
                    "Destination"
                    if kind == "text-message" and item.recipient_id is None
                    else "Reported recipient",
                    recipient,
                ),
            )
        )
        if kind in CALL_KINDS:
            fields.extend(
                (("Occurred", item.occurred_at), ("Reported duration", item.duration))
            )
            if item.import_row_id:
                row = item.import_row
                detail = f"Export row {row.number}"
                fields.extend(
                    (
                        ("Export row", row.number),
                        ("Reported contact in export", row.raw.get("Contact")),
                        ("Reported service in export", row.raw.get("Service")),
                        ("Export timestamp", row.raw.get("Date")),
                        ("Export timezone", row.batch.timezone),
                    )
                )
                deps.append(dependency("document", row.batch.document_id))
        else:
            context = getattr(item, "communication_context", None)
            event_time = item.occurred_at if legacy_text else message_event_time(item)
            fields.append(("Occurred", event_time))
            if (
                context
                and context.case_id == item.case_id
                and context.source_document.case_id == item.case_id
                and context.source_document.sha256 == context.source_sha256
            ):
                detail = f"Export row {context.source_row}"
                clock_label = "Export timestamp"
                if not legacy_text and re.fullmatch(
                    DATE_ONLY_MESSAGE_PATTERN, context.raw_timestamp
                ):
                    clock_label = "Source calendar date (time not supplied)"
                fields.extend(
                    (
                        ("Export row", context.source_row),
                        ("Reported sender in export", context.raw_sender),
                        ("Reported recipient in export", context.raw_recipient),
                        (clock_label, context.raw_timestamp),
                        ("Export timezone", context.timezone),
                        ("Message ID", context.native_message_id),
                        ("Thread ID", context.native_thread_id),
                        ("Reply to", context.reply_to_id),
                    )
                )
                deps.append(dependency("document", context.source_document_id))
            screenshot = getattr(item, "screenshot_context", None)
            if screenshot and screenshot.case_id == item.case_id:
                regions = screenshot_regions(item.case_id, item.pk, active_through)
                region = regions.order_by(
                    "image__is_archived", "position", "pk"
                ).first()
                if active_through and region is None:
                    return None
                if region is not None:
                    detail = f"{screenshot.get_app_display()} screenshot"
                    fields.append(("Screenshot app", screenshot.get_app_display()))
                    deps.append(dependency("image", region.image_id))
                if screenshot.time_source_kind in KINDS and screenshot.time_source_id:
                    clock = _screenshot_clock(
                        item.case_id,
                        screenshot.time_source_kind,
                        screenshot.time_source_id,
                        screenshot.time_source_sha256,
                        active_through,
                    )
                    if clock.exists():
                        reference = dependency(
                            screenshot.time_source_kind, screenshot.time_source_id
                        )
                        if reference not in deps:
                            deps.append(reference)
                    elif active_through:
                        return None
    elif kind.endswith("location"):
        values = item.original_data()
        fields.extend(
            (name.replace("_", " ").capitalize(), value)
            for name, value in values.items()
            if name not in {"schema", "import", "raw_row", "vehicle_id", "person_id"}
        )
        if kind == "person-location":
            fields.append(("Reported person", str(item.person)))
        if kind == "vehicle-location":
            fields.append(("Reported vehicle", str(item.vehicle)))
            if item.import_batch_id:
                detail = f"Source row {item.source_row}"
                fields.append(("Source row", item.source_row))
                if legacy_text:
                    fields.append(
                        (
                            "Source row fields",
                            json.dumps(
                                item.raw_row, sort_keys=True, ensure_ascii=False
                            ),
                        )
                    )
                else:
                    fields.extend(_value_fields("Source row", item.raw_row))
                deps.append(dependency("document", item.import_batch.document_id))
    elif kind in FILE_KINDS:
        for field in (
            "original_filename",
            "byte_size",
            "declared_content_type",
            "page_count",
            "width",
            "height",
            "duration",
            "sample_rate",
            "channel_count",
        ):
            if hasattr(item, field):
                fields.append(
                    (field.replace("_", " ").capitalize(), getattr(item, field))
                )
    return lines(fields, value_ranges=value_ranges), detail, deps


def available_file(case, item, *, strict_storage=False):
    if not getattr(item, "file", None):
        return True
    try:
        return original_exists(private_file(item, case.pk), strict=strict_storage)
    except FileNotFoundError:
        return False


@dataclass
class Material:
    locator: dict
    url: str
    text: str
    literal_ranges: tuple[tuple[int, int], ...] = ()
    # Used only when offering retained versions for analysis. The citation
    # locator and its saved version remain independent of picker controls.
    attachment_id: str | None = None
    geocode_candidate: int | None = None
    # Resolve display names and local clocks afresh, outside saved locators.
    message: dict | None = None
    sighting_anchor: str = ""


def quote_text(locator, start, text, size, *, body_only=False):
    """Keep generated labels and checksums out of a quotation from the body."""
    body_end = locator.get("metadata_start", 0) - 1
    if start < body_end:
        size = min(size, body_end - start)
    elif body_only:
        return ""
    return text[:size]


def make_material(
    surface,
    kind,
    evidence_id,
    item,
    deps,
    label,
    url,
    *,
    version,
    suffix="",
    gap="",
    start,
    size,
    value_ranges=None,
):
    """Use the same citation text at discovery, reading and verification."""
    body_length = getattr(item, "body_length", 0)
    value_offset = body_length + int(bool(body_length and suffix))
    if body_length and suffix:
        suffix = "\n" + suffix
    version = digest(
        json.dumps(
            [version, getattr(item, "body_digest", ""), suffix, label],
            ensure_ascii=False,
        )
    )
    locator = {
        "key": f"{surface}:{kind}:{item.pk}",
        "surface": surface,
        "pk": str(item.pk),
        "record_key": f"{kind}:{evidence_id or item.pk}",
        "kind": kind,
        "evidence_id": str(evidence_id) if evidence_id else None,
        "dependencies": deps,
        "version": version,
        "length": body_length + len(suffix),
        "gap": gap,
        "label": label,
    }
    if getattr(item, "body_revision", None) is not None:
        locator["verified_body"] = {
            "revision": item.body_revision,
            "digest": item.body_digest,
            "length": body_length,
        }
    if surface in ("finding", "passage"):
        locator["result_id"] = str(item.result_id)
    if surface == "original":
        locator["metadata_start"] = value_offset
    text = (
        getattr(item, "body_window", "")
        + suffix[max(0, start - body_length) : max(0, start + size - body_length)]
    )
    literal_ranges = []
    if value_ranges is not None:
        if body_length:
            literal_ranges.append((0, body_length))
        literal_ranges.extend(
            (value_offset + first, value_offset + last) for first, last in value_ranges
        )
    return Material(locator, url, text, tuple(literal_ranges))


def _original_material(
    case,
    surface,
    kind,
    item,
    start,
    size,
    include_archived,
    through,
    value_ranges,
    hosted_metadata,
    legacy_text,
    strict_storage,
    check_files,
):
    gap = ""
    if surface == "original":
        original = item
        metadata = original_metadata(
            original,
            kind,
            value_ranges=value_ranges,
            hosted_metadata=hosted_metadata,
            legacy_text=legacy_text,
            active_through=None if include_archived else through,
        )
        if metadata is None:
            return None
        suffix, detail, deps = metadata
        if kind == "text" and item.body_digest != item.sha256:
            gap = "Original text failed its integrity check."
            if size:
                return None
        label = f"{KIND_LABELS[kind]} · {original.title}"
        if detail:
            label += " · " + detail
    else:
        original = item.call
        deps = [dependency(kind, original.pk)]
        suffix = lines(
            (("Recording", item.original_filename), ("Bytes", item.byte_size)),
            value_ranges=value_ranges,
        )
        heading = "Supplied transcript" if item.body_length else "Recording"
        label = f"{heading} · {original.title}"
    if check_files and not available_file(case, item, strict_storage=strict_storage):
        gap = "Original file is unavailable."
        if size:
            return None
    elif not size and (
        kind in FILE_KINDS
        or surface == "attachment"
        and item.file
        and not item.body_length
    ):
        attachment_id = item.pk if surface == "attachment" else None
        if not _has_usable_passage(
            case, kind, original, attachment_id, include_archived, through
        ):
            gap = (
                "Recording has no retained transcript available in this scope."
                if attachment_id
                else "File content has no retained extraction available in this scope."
            )
    url = reverse("core:evidence:detail", args=(case.pk, kind, original.pk))
    if surface == "attachment":
        url = call_attachment_url(case.pk, kind, original.pk, item.pk)
    elif kind == "text-message":
        url = message_url(case, original)
    elif kind.endswith("location"):
        url += "#location-heading"
    elif kind in CALL_KINDS:
        url += "#communication-heading"
    found = make_material(
        surface,
        kind,
        original.pk,
        item,
        deps,
        label,
        url,
        version=[original.sha256, item.sha256],
        suffix=suffix,
        gap=gap,
        start=start,
        size=size,
        value_ranges=value_ranges,
    )

    if hosted_metadata and surface == "original":
        found.locator["hosted_metadata"] = True
    if kind == "text-message" and surface == "original":
        from .lineage import message_lineage

        found.locator["message_lineage"] = message_lineage(item)
        clock = message_event_time(original)
        found.message = {
            "sender": str(original.sender),
            "instant": clock.isoformat() if clock else None,
            "when": message_time_label(
                clock, None if clock else reported_message_day(original)
            ),
        }
    return found


def active_result_links(case, through, result_ids):
    """Cover finding-only imports and unsampled screenshot messages together."""
    links = AnalysisFindingSource.objects.filter(
        case=case,
        finding__case=case,
        finding__result_id__in=result_ids,
        kind__in=IMPORT_DOCUMENT,
    )
    # Avoid expanding manifests or joining original rows for unrelated results.
    candidates = successful_results(case).filter(
        Exists(ScreenshotMessageContext.objects.filter(case=case)),
        pk__in=result_ids,
        run__inputs__contains=[{"kind": "text-message"}],
    )
    if not links.values("pk").union(candidates.values("pk"), all=True).exists():
        return True
    inactive = Q()
    for kind in IMPORT_DOCUMENT:
        original = scoped_evidence(case, kind).filter(pk=OuterRef("evidence_id"))
        inactive |= Q(kind=kind) & ~Exists(active_at_cutoff(original, kind, through))
    screenshots = _inactive_screenshots(case, through, result_ids)
    return (
        not links.filter(inactive)
        .values("pk")
        .union(screenshots.values("pk"), all=True)
        .exists()
    )


def _inactive_screenshots(case, through, result_ids):
    """Check all selected messages, even when a report cites only a sample."""
    ids = list(result_ids)
    messages = RawSQL(
        """
        SELECT CASE WHEN pg_input_is_valid(member->>'evidence_id', 'uuid')
                    THEN (member->>'evidence_id')::uuid END
          FROM core_analysisresult result
          JOIN core_analysisrun run
            ON run.id = result.run_id AND run.case_id = result.case_id
          CROSS JOIN LATERAL jsonb_array_elements(
              CASE WHEN jsonb_typeof(run.inputs) = 'array' THEN run.inputs END
          ) AS member
         WHERE result.case_id = %s AND result.id = ANY(%s::uuid[])
           AND member->>'kind' = 'text-message'
        UNION ALL
        SELECT source.evidence_id
          FROM core_analysisfinding finding
          JOIN core_analysisfindingsource source ON source.finding_id = finding.id
              AND source.case_id = finding.case_id AND source.kind = 'text-message'
         WHERE finding.case_id = %s AND finding.result_id = ANY(%s::uuid[])
        """,
        (case.pk, ids, case.pk, ids),
    )
    regions = screenshot_regions(case, OuterRef("message_id"), through)
    active_clock = Q(time_source_id__isnull=True)
    for kind in KINDS:
        clock = _screenshot_clock(
            case,
            kind,
            OuterRef("time_source_id"),
            OuterRef("time_source_sha256"),
            through,
        )
        active_clock |= Q(time_source_kind=kind) & Exists(clock)
    return ScreenshotMessageContext.objects.filter(
        ~Exists(regions) | ~active_clock, case=case, message_id__in=messages
    )


def _prior_references(inputs, parameters):
    refs = parameters.get("finding_refs", [])
    if not isinstance(inputs, list) or not isinstance(refs, list) or len(refs) > 500:
        raise AnalysisError("invalid_source_chain")
    parents = {
        UUID(str(entry["result_id"]))
        for entry in inputs
        if entry.get("result_id") is not None
    }
    for ref in refs:
        if type(ref["item_index"]) is not int or ref["item_index"] < 0:
            raise AnalysisError("invalid_source_chain")
        parents.add(UUID(str(ref["result_id"])))
    return parents


def _matching_prior_sources(cache, manifests):
    """Apply the direct resolver's source and finding checks to each copied link."""

    def identity(entry):
        return (
            entry["kind"],
            entry["evidence_id"],
            entry.get("attachment_id"),
            entry["sha256"],
        )

    originals = {}
    needed = set()
    for inputs, parameters in manifests.values():
        for entry in inputs:
            if entry.get("result_id") is None:
                continue
            parent = UUID(str(entry["result_id"]))
            if parent not in originals:
                originals[parent] = {
                    identity(source) for source in manifests[parent][0]
                }
            if identity(entry) not in originals[parent]:
                return False
        if refs := parameters.get("finding_refs"):
            snapshots = {entry["id"]: entry for entry in inputs}
            grouped = {}
            for ref in refs:
                grouped.setdefault(UUID(str(ref["result_id"])), set()).add(
                    ref["item_index"]
                )
            for parent, indices in grouped.items():
                if any(
                    snapshots.get(source["id"]) != source
                    for source in manifests[parent][0]
                ):
                    return False
                if cached := cache.finding_results.get(str(parent)):
                    if not indices <= cached[1]:
                        return False
                else:
                    needed.update((parent, index) for index in indices)
    for page in batched(needed, 500, strict=False):
        pairs = Q()
        for pk, index in page:
            pairs |= Q(result_id=pk, item_index=index)
        if AnalysisFinding.objects.filter(pairs, case=cache.case).count() != len(page):
            return False
    return True


def _active_prior_results(cache):
    """Recheck earlier imports, including inputs omitted from copied results."""
    manifests = {}
    for result in chain(
        cache.prior_results.values(), (r for r, _ in cache.finding_results.values())
    ):
        if result.created_at > cache.through:
            return False
        manifests[result.pk] = result.run.inputs, result.run.parameters
    if not manifests:
        return True
    parents = {pk: _prior_references(*manifest) for pk, manifest in manifests.items()}
    level = set(parents)
    remaining = settings.PANDECT_ANALYSIS_MAX_BYTES
    inputs = []
    # Reuse loaded manifests. Only fetch missing ones, one level at a time.
    # Follow shared paths at every depth so cycles and long paths fail closed.
    for _ in range(8):
        if not level:
            break
        if len(level | parents.keys()) > settings.PANDECT_ANALYSIS_MAX_SOURCES:
            return False
        if missing := level - parents.keys():
            rows = successful_results(cache.case).filter(
                pk__in=missing, created_at__lte=cache.through
            )
            remaining -= payload_bytes(rows, "run__inputs", "run__parameters")
            if remaining < 0:
                return False
            for pk, entries, parameters in rows.values_list(
                "pk", "run__inputs", "run__parameters"
            ):
                parents[pk] = _prior_references(entries, parameters)
                manifests[pk] = entries, parameters
                inputs.extend(entries)
            if missing - parents.keys():
                return False
        level = {parent for pk in level for parent in parents[pk]}
    if level or not _matching_prior_sources(cache, manifests):
        return False
    if inputs:
        earlier = SourceResolutionCache(
            cache.case, active_only=True, through=cache.through, with_content=False
        )
        earlier.prepare(inputs)
        for entry in inputs:
            item, attachment = earlier.original(entry)
            if (attachment or item).sha256 != entry["sha256"]:
                return False
    return active_result_links(cache.case, cache.through, parents)


def result_sources(
    case,
    result,
    include_archived,
    *,
    through=None,
    strict_storage=False,
    with_content=None,
    check_files=True,
):
    run = result.run
    active = through is not None and not include_archived
    if with_content is None:
        # Discovery can share one resolution across every finding in this run.
        with_content = needs_passage_content(run.operation)
    cache = SourceResolutionCache(
        case,
        with_content=with_content,
        active_only=not include_archived,
        defer_files=active,
        check_files=check_files,
        through=through,
        strict_storage=strict_storage,
    )
    try:
        if active and not active_result_links(case, through, [result.pk]):
            return []
        sources = resolve_inputs(run, case, cache=cache)
        if active:
            # An unrelated storage outage must not block withdrawal when an
            # earlier result is inactive. Include nested originals in source order.
            if not _active_prior_results(cache):
                return []
            cache.check_deferred_files()
    except (
        AnalysisError,
        Http404,
        ValidationError,
        TypeError,
        KeyError,
        ValueError,
        AttributeError,
    ):
        return []
    if not include_archived and any(s.item.is_archived for s in sources):
        return []
    return sources


def _passage_original(passage, sources):
    identity = passage_identity(passage)
    return next(
        (s.item for s in sources if resolved_source_identity(s) == identity),
        None,
    )


def _has_usable_passage(case, kind, original, attachment_id, include_archived, through):
    # All pages of a retained result share its full source dependency check.
    versions = (
        rows(case, "passage", "", include_archived, through)
        .filter(
            kind=kind,
            evidence_id=original.pk,
            evidence_sha256=original.sha256,
            attachment_id=attachment_id,
        )
        .defer("text", "anchors")
        .order_by("result_id")
        .distinct("result_id")
    )
    return any(
        _passage_original(
            p, result_sources(case, p.result, include_archived, through=through)
        )
        is not None
        for p in versions.iterator(chunk_size=25)
    )


def _passage_label(item, original):
    method = {
        "native_text": "Extracted text",
        "ocr": "OCR text",
        "plate_ocr": "Plate OCR candidate",
        "transcription": "Transcribed speech · AI suggestion",
    }[item.result.run.operation]
    label = f"{method} · {original.title}"
    for anchor in item.anchors:
        if "page" in anchor:
            return f"{label} · Page {anchor['page']}"
        if "start_seconds" in anchor and "end_seconds" in anchor:
            return (
                f"{label} · {anchor['start_seconds']}–{anchor['end_seconds']} seconds"
            )
    return label


def _estimate_text(stored, value_ranges):
    """Index the returned estimate once, without the request or raw response."""
    from core.analysis.address_estimates import address_estimate

    values = stored.get("values")
    if not isinstance(values, dict) or address_estimate(stored) is None:
        return ""

    def detail(key):
        value = values.get(key)
        return value if isinstance(value, str) and "://" not in value else ""

    attribution = dict.fromkeys(
        filter(None, (detail("Attribution"), detail("licence")))
    )
    return lines(
        [
            ("Address estimate", detail("address")),
            ("Latitude", values["latitude"]),
            ("Longitude", values["longitude"]),
            ("Granularity", detail("granularity")),
            ("Lookup source", detail("Lookup source")),
            ("Reference version", detail("Reference version")),
            ("Attribution", " · ".join(attribution)),
        ],
        value_ranges=value_ranges,
    )


def suggested_finding(item):
    """Attribute an individual finding, including within mixed-method reports."""
    return (
        isinstance(item.canonical_item, dict)
        and isinstance(item.canonical_item.get("values", {}), dict)
        and is_ai_suggestion(item.result.run.operation, item.canonical_item)
    )


def material(
    case,
    surface,
    kind,
    item,
    include_archived,
    start=0,
    size=0,
    *,
    sources=None,
    through=None,
    literal=False,
    hosted_metadata=False,
    legacy_text=False,
    strict_storage=False,
    check_files=True,
    historical=False,
):
    if through is None and not include_archived and not historical:
        through = timezone.now()
    value_ranges = [] if literal else None
    if surface in ("original", "attachment"):
        return _original_material(
            case,
            surface,
            kind,
            item,
            start,
            size,
            include_archived,
            through,
            value_ranges,
            hosted_metadata,
            legacy_text,
            strict_storage,
            check_files,
        )
    run = item.result.run
    if sources is None:
        sources = result_sources(
            case,
            item.result,
            include_archived,
            through=through,
            strict_storage=strict_storage,
            with_content=surface == "finding"
            and needs_passage_content(run.operation, item.label),
            check_files=check_files,
        )
    report_detail = getattr(item, "catalogue_visibility", "") == "report_detail"
    if report_detail:
        from core.analysis.report_suggestions_v1 import (
            eligible_detail,
            suggestion_values,
        )

        if not eligible_detail(
            run.operation, item.canonical_item, {str(source.id) for source in sources}
        ):
            return None
    # An unsupported suggestion is a searchable assertion. A failed verification
    # of declared inputs must never turn it into a source-free suggestion.
    suggestion = surface == "finding" and suggested_finding(item)
    if not sources and not (suggestion and not run.inputs):
        return None
    deps = [
        dependency(k, pk)
        for k, pk in sorted({(s.kind, str(s.item.pk)) for s in sources})
    ]
    suffix = ""
    if surface == "passage":
        original = _passage_original(item, sources)
        if original is None:
            return None
        kind, evidence_id = item.kind, item.evidence_id
        label = _passage_label(item, original)
    else:
        stored = item.canonical_item
        by_id = {str(s.id): s for s in sources}
        uncited = (
            suggestion
            and stored.get("source_ids", []) == []
            and isinstance(stored.get("text", ""), str)
        )
        if (
            len(by_id) != len(sources)
            or not (uncited or has_available_citations(run.operation, stored, by_id))
            or stored.get("label") != item.label
        ):
            return None
        cited = [by_id[key] for key in stored.get("source_ids", [])]
        origins = {(s.kind, str(s.item.pk)) for s in cited}
        kind, evidence_id = (
            next(iter(origins)) if len(origins) == 1 else ("finding", None)
        )
        attribution = "AI suggestion" if suggestion else "Derived finding"
        label = f"{attribution} · {stored['label']}"
        if legacy_text:
            suffix = finding_text(stored)
        elif run.operation == "geocode_locations":
            suffix = _estimate_text(stored, value_ranges)
            if not suffix:
                return None
            label = f"Address estimate · Result {item.item_index + 1}"
        else:
            fields = (
                suggestion_values(stored).items()
                if report_detail
                else _value_fields("Detail", stored.get("values", {}), analysis=True)
            )
            suffix = lines(
                [
                    ("Suggestion" if report_detail else "Finding", stored["label"]),
                    ("Text", stored.get("text")),
                    *fields,
                ],
                value_ranges=value_ranges,
            )
    found = make_material(
        surface,
        kind,
        evidence_id,
        item,
        deps,
        label,
        retained_finding_url(case.pk, run, item.item_index),
        version=[str(item.result_id), item.item_index],
        gap="The retained analysis reports partial coverage."
        if run.status == "partial"
        else "",
        suffix=suffix,
        start=start,
        size=size,
        value_ranges=value_ranges,
    )
    if surface == "passage" and item.attachment_id:
        found.attachment_id = str(item.attachment_id)
    if surface == "finding" and run.operation == "sighting_group":
        values = stored.get("values")
        anchor = values.get("anchor") if isinstance(values, dict) else None
        if isinstance(anchor, dict):
            for source in cited:
                if str(source.id) == anchor.get("source_id"):
                    found.sighting_anchor = source.item.title
                    break
    if not legacy_text and (
        surface == "finding" or run.operation in ("transcription", "plate_ocr")
    ):
        found.locator["origin"] = (
            "ai" if suggestion or surface == "passage" else "derived"
        )
        found.locator["review"] = (
            AnalysisReview.objects.filter(
                case=case, result_id=item.result_id, item_index=item.item_index
            )
            .order_by("-created_at", "pk")
            .values_list("decision", flat=True)
            .first()
            or ""
        )
    if (
        surface == "finding"
        and run.operation == "geocode_locations"
        and not legacy_text
    ):
        # The decision is live presentation metadata, never a claim embedded
        # in the immutable words sent for indexing.
        found.geocode_candidate = item.item_index
        found.locator["origin"] = "estimate"
        found.locator["label"] += (
            " · Selected for spatial analysis"
            if found.locator["review"] == AnalysisReview.Decision.ACCEPTED
            else " · Not selected for spatial analysis"
        )
    if surface == "finding" and evidence_id is None:
        found.locator["cited_originals"] = sorted(f"{k}:{pk}" for k, pk in origins)
    return found


def candidate_rows(
    case, include_archived, through, filters, original_kinds, count_filters
):
    from .search_scope import scope_rows

    for surface, kind in surfaces():
        if original_kinds is not None and (
            surface != "original" or kind not in original_kinds
        ):
            continue
        queryset = scope_rows(
            rows(case, surface, kind, include_archived, through),
            case,
            surface,
            kind,
            filters,
            include_recordings=True,
        )
        if count_filters:
            from .engine_counts import count_candidates

            queryset = count_candidates(
                queryset, case, kind, count_filters, through=through
            )
        yield surface, kind, queryset


def discover(
    case,
    include_archived,
    *,
    through=None,
    original_kinds=None,
    count_filters=None,
    review=False,
    filters=None,
    selected_rows=None,
):
    """Stream the evidence inventory without loading whole text bodies or recordings."""
    from .search_scope import dependencies_in_scope

    if not include_archived and through is None:
        through = timezone.now()
    if selected_rows is None:
        selected_rows = candidate_rows(
            case, include_archived, through, filters, original_kinds, count_filters
        )
    for surface, kind, queryset in selected_rows:
        sources, last_result, scoped = None, None, None
        if surface in ("passage", "finding"):
            queryset = queryset.order_by("result_id", "item_index", "pk")
        for item in clipped(
            queryset, body_field(surface, kind), review=review
        ).iterator(chunk_size=50):
            if getattr(item, "result_id", None) != last_result:
                last_result = item.result_id
                sources = result_sources(
                    case, item.result, include_archived, through=through
                )
                scoped = None
            found = material(
                case,
                surface,
                kind,
                item,
                include_archived,
                sources=sources,
                through=through,
            )
            if found:
                if filters and surface in ("finding", "passage"):
                    if scoped is None:
                        scoped = dependencies_in_scope(case, found.locator, filters)
                    if not scoped:
                        continue
                yield found.locator


def read_window(
    case,
    locator,
    start=0,
    size=1600,
    *,
    include_archived=False,
    review=False,
    literal=False,
    through=None,
    approved_run=None,
):
    if not include_archived and through is None:
        through = timezone.now()
    return _read_window(
        case,
        locator,
        start,
        size,
        include_archived=include_archived,
        review=review,
        literal=literal,
        through=through,
        approved_run=approved_run,
    )


def read_saved_window(
    case, locator, start, size, *, include_archived=False, check_files=True
):
    """Resolve published history using its original, version-checked wording."""
    return _read_window(
        case,
        locator,
        start,
        size,
        include_archived=include_archived,
        saved=True,
        check_files=check_files,
    )


def _read_window(
    case,
    locator,
    start,
    size,
    *,
    include_archived=False,
    review=False,
    literal=False,
    saved=False,
    check_files=True,
    through=None,
    approved_run=None,
):
    if (
        not isinstance(locator, dict)
        or type(locator.get("length")) is not int
        or type(start) is not int
        or not 0 <= start <= locator["length"]
        or type(size) is not int
        or not 0 < size <= MAX_WINDOW
    ):
        return None
    surface = locator.get("surface")
    kind = locator.get("kind") if surface in ("original", "attachment") else ""
    try:
        pk = UUID(locator["pk"])
    except ValueError, KeyError, AttributeError, TypeError:
        return None
    from core.case_search import annotations

    if surface in annotations.TYPES:
        found = annotations.read(
            case, surface, pk, start, size, through=through, check_files=check_files
        )
    elif surface == "record":
        from core.case_search.material import read_record

        found = read_record(case, locator, pk, start, size)
    elif surface == "trip":
        from .trips import read_trip_material

        found = read_trip_material(case, pk, start, size, through=through)
    elif surface == "report":
        from .analysis_reports import read_analysis_material

        found = read_analysis_material(
            case,
            pk,
            start,
            size,
            through=through,
            check_files=check_files,
            historical=saved or include_archived,
        )
    else:
        if (surface, kind) not in surfaces():
            return None
        queryset = rows(
            case,
            surface,
            kind,
            include_archived,
            through,
            retained=True,
            include_run_details=saved,
            approved_run=approved_run,
        ).filter(pk=pk)
        item = clipped(
            queryset,
            body_field(surface, kind),
            start,
            size,
            review=review,
            verified_body=locator.get("verified_body"),
        ).first()
        if item is None:
            return None
        options = {
            "literal": literal,
            "check_files": check_files,
            "hosted_metadata": locator.get("hosted_metadata") is True,
            "through": through,
            "historical": saved,
        }
        found = material(
            case, surface, kind, item, include_archived, start, size, **options
        )
        if saved and found and found.locator["version"] != locator.get("version"):
            # Old citations used a different message clock or serialized
            # structured values as JSON. Only the pinned digest may reopen it.
            if not (
                kind == "text-message"
                and message_event_time(item) is None
                or kind == "vehicle-location"
                and item.import_batch_id
                or surface == "finding"
                and "origin" not in locator
            ):
                return None
            options["legacy_text"] = True
            found = material(
                case, surface, kind, item, include_archived, start, size, **options
            )
    if (
        saved
        and found
        and found.geocode_candidate is not None
        and locator.get("review") != found.locator["review"]
    ):
        # Saved wording and item identity remain pinned. A later choice changes
        # only the displayed decision. Active work still requires a fresh read.
        found.locator["label"] += " · Selection changed since this reply"
        locator = locator | {"review": found.locator["review"]}
    if found is None or any(
        found.locator[k] != locator.get(k)
        for k in (
            "version",
            "key",
            "record_key",
            "evidence_id",
            "kind",
            "length",
            "dependencies",
            "result_id",
            "item_index",
            "chat_turn_id",
            "metadata_start",
            "selected_count",
            "origin",
            "review",
            "start_at",
            "end_at",
        )
        if k in found.locator and (k not in ("origin", "review") or k in locator)
    ):
        return None
    if "message_lineage" in locator and locator["message_lineage"] != found.locator.get(
        "message_lineage"
    ):
        return None
    result = {
        "text": found.text,
        "start": start,
        "url": found.url,
        "label": found.locator["label"],
    }
    if saved and found.message:
        result["message"] = found.message
    if "verified_body" in found.locator:
        result["verified_body"] = found.locator["verified_body"]
    if literal:
        result["literal_ranges"] = found.literal_ranges
    return result


def cite(
    case,
    locator,
    start,
    quote,
    *,
    include_archived=False,
    read=None,
    with_attribution=False,
):
    if not isinstance(quote, str) or not quote.strip() or len(quote) > MAX_WINDOW:
        return None
    window = (read or read_window)(
        case,
        locator,
        start,
        len(quote),
        include_archived=include_archived,
    )
    if window is None or window["text"] != quote:
        return None
    end = start + len(quote)
    url = window["url"]
    if (
        locator["surface"] == "original"
        and locator["kind"] == "text"
        and end < locator["metadata_start"]
    ):
        url = reverse(
            "core:evidence:detail",
            args=(case.pk, "text", locator["pk"]),
            query={"passage": f"{start}-{end}"},
            fragment="cited-passage",
        )
    citation = {
        "quote": quote,
        "start": start,
        "end": end,
        "url": url,
        "label": window["label"],
    }
    if locator["surface"] == "original" and locator["kind"] == "text-message":
        # Display attribution is local to the reader. Keep the stored
        # citation identical when it is reopened after an upgrade.
        if with_attribution and window.get("message"):
            citation["message"] = window["message"]
        original_url = reverse(
            "core:evidence:detail", args=[case.pk, "text-message", locator["pk"]]
        )
        if url != original_url:
            citation["original_url"] = original_url
    return citation
