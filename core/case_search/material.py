"""Read a bounded window and canonical locator directly from the authorized case."""

from collections import defaultdict
from datetime import datetime

from django.db.models import Count, Exists, OuterRef, Value
from django.db.models.functions import Coalesce, JSONArray, JSONObject
from django.urls import reverse

from core.analysis.published import PASSAGE_OPERATIONS, archived_result_ids
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence.source_clocks import message_event_clock
from core.evidence.types import CALL_KINDS, FILE_KINDS, KIND_LABELS
from core.evidence_chat import corpus
from core.models import AnalysisRun, HostedSearchItem, HostedSearchSource
from socialmedia.models import SocialAccount

from . import annotations, conversations
from .cloudflare import HostedSearchError
from .retained import retained_passages
from .sources import dated, sources

RECORDS = {
    "person": (
        "people:detail",
        ("first_name", "last_name", "email", "phone_number", "address", "notes"),
    ),
    "vehicle": (
        "vehicle:detail",
        ("make", "model", "year", "color", "license_plate", "vin", "notes"),
    ),
    "poi": (
        "geo:poi_detail",
        ("kind", "custom_label", "latitude", "longitude", "address", "source", "notes"),
    ),
}
WINDOW = 2048


def surfaces():
    return (
        *corpus.surfaces(),
        *(("record", kind) for kind in RECORDS),
        ("social", "person"),
        ("report", ""),
        ("trip", "possible-trip"),
        *((key, "") for key in annotations.TYPES),
    )


def message_search_date(case, *, through=None):
    return Coalesce(
        message_event_clock(case, through=through), "collected_at", "created_at"
    )


def event_dates(case, source, locator):
    """Use the same primary date or trip interval as the case's structured filters."""
    if "dates" in locator:
        return locator["dates"]
    if source.surface == "trip":
        return tuple(
            datetime.fromisoformat(locator[key]) for key in ("start_at", "end_at")
        )
    if source.surface in ("original", "passage", "attachment"):
        kind = locator["kind"]
        source_rows = sources(case, kind)
        if kind == "text-message":
            queryset = source_rows.queryset.annotate(hit_date=message_search_date(case))
        else:
            queryset = dated(source_rows)
        queryset = queryset.filter(pk=locator["evidence_id"])
        field = "hit_date"
    else:
        queryset = rows(case, source.surface, source.kind).filter(pk=source.source_key)
        field = (
            "result__run__created_at" if source.surface == "finding" else "created_at"
        )
    stamp = queryset.values_list(field, flat=True).first()
    return (stamp, stamp) if stamp else None


def rows(case, surface, kind, through=None):
    if surface in annotations.TYPES:
        return annotations.rows(case, surface, through)
    if surface == "report":
        from core.evidence_chat.analysis_reports import eligible_results

        # Large reports cite a sample. Check the full input manifest before
        # reading or uploading a report, including uncited imported children.
        qs = (
            eligible_results(case)
            .exclude(run__operation__in=("evidence_chat", "narrative_relationships"))
            .exclude(
                pk__in=archived_result_ids(case, through=through, include_imports=True)
            )
        )
        return qs.filter(created_at__lte=through) if through else qs
    if surface == "trip":
        from geo.trip_citations import citation_trips

        qs = citation_trips(case)
        return qs.filter(generation__finished_at__lte=through) if through else qs
    if surface == "social":
        qs = SocialAccount.objects.filter(person__case=case).select_related("person")
        return qs.filter(updated_at__lte=through) if through else qs
    if surface == "record":
        qs = dated(sources(case, kind))
        return qs.filter(updated_at__lte=through) if through else qs
    qs = corpus.rows(case, surface, kind, False, through)
    if surface == "passage":
        return qs.exclude(
            result_id__in=archived_result_ids(
                case, through=through, include_imports=True
            )
        )
    return qs


def missing_files(qs, case, kind, surface, through):
    """Classify each eligible file before matching text, once across all versions."""
    if surface != "attachment" and (surface != "original" or kind not in FILE_KINDS):
        return 0, 0, 0
    if surface == "attachment":
        qs = qs.filter(transcript="")
    if not qs.exists():
        return 0, 0, 0
    passages = (
        retained_passages(case, kind)
        .filter(result__run__operation__in=PASSAGE_OPERATIONS, text__regex=r"\S")
        .exclude(
            result_id__in=archived_result_ids(
                case, through=through, include_imports=True
            )
        )
    )
    if through:
        passages = passages.filter(result__created_at__lte=through)
    target = {"kind": Value(kind), "sha256": OuterRef("sha256")}
    if surface == "attachment":
        parent = "phone_call" if kind == "phone-call" else "facetime"
        passages = passages.filter(
            attachment_id=OuterRef("pk"),
            evidence_id=OuterRef(parent),
            evidence_sha256=OuterRef(f"{parent}__sha256"),
        )
        target.update(attachment_id=OuterRef("pk"), evidence_id=OuterRef(parent))
    else:
        passages = passages.filter(
            evidence_id=OuterRef("pk"),
            evidence_sha256=OuterRef("sha256"),
            attachment_id=None,
        )
        target["evidence_id"] = OuterRef("pk")
    failures = AnalysisRun.objects.filter(
        case=case,
        operation__in=PASSAGE_OPERATIONS,
        status="failed",
        inputs__contains=JSONArray(JSONObject(**target)),
    )
    if through:
        failures = failures.filter(created_at__lte=through)
    # A complete alternative supersedes the coverage gap, but every retained
    # passage remains searchable. Failed attempts qualify only missing text.
    complete = passages.filter(result__run__status="complete")
    incomplete = qs.filter(~Exists(complete))
    groups = (
        incomplete.order_by()
        .values(has_text=Exists(passages))
        .annotate(total=Count("pk"), failed=Count("pk", filter=Exists(failures)))
    )
    missing = failed = partial = 0
    for group in groups:
        if group["has_text"]:
            partial += group["total"]
        else:
            missing += group["total"]
            failed += group["failed"]
    return missing, failed, partial


def extraction_coverage(case):
    totals = {
        "missing_extractions": 0,
        "failed_extractions": 0,
        "partial_extractions": 0,
    }
    for surface, kinds in (("original", FILE_KINDS), ("attachment", CALL_KINDS)):
        for kind in kinds:
            missing, failed, partial = missing_files(
                rows(case, surface, kind), case, kind, surface, None
            )
            totals["missing_extractions"] += missing
            totals["failed_extractions"] += failed
            totals["partial_extractions"] += partial
    return totals


def source_count(case):
    """Count the worker's discovery inventory before passage preparation."""

    def candidates(surface, kind):
        records = rows(case, surface, kind)
        if surface == "note":
            # A completed reply may have lost a dependency. Preparation
            # resolves its citations in bounded batches. Keep unexamined
            # notes in scope but exclude those it has already withdrawn.
            windows = HostedSearchItem.objects.filter(source_id=OuterRef("pk")).exclude(
                status="delete"
            )
            withheld = HostedSearchSource.objects.filter(
                ~Exists(windows),
                index__case_key=case.pk,
                index__retired=False,
                index__r2_bucket="",
                surface="note",
                dirty=False,
            )
            records = records.exclude(pk__in=withheld.values("source_key"))
        return records.order_by().values_list("pk", flat=True)

    first, *others = (candidates(surface, kind) for surface, kind in surfaces())
    # Each surface is separate work, even if two surfaces share a UUID.
    return first.union(*others, all=True).count()


def _read(
    case,
    source,
    start=0,
    through=None,
    filters=None,
    *,
    chat_scope=False,
    window=WINDOW,
    local=False,
):
    surface, kind = source.surface, source.kind
    if (surface, kind) == conversations.MESSAGE and hasattr(source, "group_members"):
        members = list(
            source.group_members.filter(
                index_id=source.index_id,
                surface=surface,
                kind=kind,
            ).values_list("source_key", flat=True)[: conversations.MAX_MESSAGES]
        )
        if members:
            return (
                None
                if start
                else conversations.read(
                    case, source, members, through, filters, chat_scope
                )
            )
    if surface in annotations.TYPES:
        return annotations.read(
            case,
            surface,
            source.source_key,
            start,
            window,
            through=through,
            filters=filters,
            check_files=not local,
        )
    qs = rows(case, surface, kind, through).filter(pk=source.source_key)
    if surface == "report":
        from core.evidence_chat.analysis_reports import read_analysis_material

        if filters and filters.get("record_type") not in (None, "", "report"):
            return None
        if filters and filters.get("start"):
            qs = qs.filter(created_at__gte=filters["start"])
        if filters and filters.get("end"):
            qs = qs.filter(created_at__lt=filters["end"])
        if not qs.exists():
            return None
        return read_analysis_material(
            case,
            source.source_key,
            start,
            window,
            through=through,
            strict_storage=not local,
            check_files=not local,
        )
    if filters and surface not in ("record", "social", "trip"):
        from core.evidence_chat.search_scope import scope_rows

        values = {
            k: v
            for k, v in filters.items()
            if k in ("record_type", "end", "start") and v
        }
        if values.get("record_type") == "finding":
            if surface != "finding":
                return None
            values.pop("record_type")
        if surface == "finding":
            if after := values.get("start"):
                qs = qs.filter(result__run__created_at__gte=after)
            if before := values.get("end"):
                qs = qs.filter(result__run__created_at__lt=before)
        elif surface == "original" and kind == "text-message" and not chat_scope:
            if values.get("record_type", kind) != kind:
                return None
            qs = qs.alias(hit_date=message_search_date(case, through=through))
            if after := values.get("start"):
                qs = qs.filter(hit_date__gte=after)
            if before := values.get("end"):
                qs = qs.filter(hit_date__lt=before)
        else:
            qs = scope_rows(qs, case, surface, kind, values, include_recordings=True)
    if filters and surface in ("record", "social", "trip"):
        if filters.get("record_type") and kind != filters["record_type"]:
            return None
        if after := filters.get("start"):
            qs = qs.filter(
                **{
                    (
                        {
                            "trip": "end_at",
                            "social": "created_at",
                            "record": "hit_date",
                        }[surface]
                    )
                    + "__gte": after
                }
            )
        if before := filters.get("end"):
            qs = qs.filter(
                **{
                    (
                        {
                            "trip": "start_at",
                            "social": "created_at",
                            "record": "hit_date",
                        }[surface]
                    )
                    + "__lt": before
                }
            )
    if surface == "trip":
        from core.evidence_chat.trips import read_trip_material

        if not qs.exists():
            return None
        return read_trip_material(
            case, source.source_key, start, window, through=through
        )
    if surface in ("record", "social"):
        row = qs.first()
        if row is None:
            return None
        return record_material(case, surface, kind, row, start, window)
    item = corpus.clipped(qs, corpus.body_field(surface, kind), start, window).first()
    if item is None:
        return None
    found = corpus.material(
        case,
        surface,
        kind,
        item,
        False,
        start,
        window,
        through=through,
        hosted_metadata=True,
        literal=True,
        strict_storage=not local,
        check_files=not local,
    )
    if found and filters and surface == "finding":
        if filters.get("record_type") not in (
            None,
            "",
            "finding",
        ):
            return None
    return found


def record_material(case, surface, kind, row, start, size, *, omit_notes=False):
    route, fields = RECORDS[kind]
    key = row.pk
    label = (
        f"Case {kind} record · {row.hit_title}"
        if surface == "record"
        else f"Reported social account · {row.person}"
    )
    if surface == "social":
        fields = ("platform", "username", "source")
        key = row.person_id
    elif omit_notes:
        fields = tuple(field for field in fields if field != "notes")
    details = [(f.replace("_", " "), getattr(row, f)) for f in fields]
    if surface == "social" or kind == "poi":
        details.insert(0, ("Reported person", str(row.person)))
    ranges = []
    suffix = corpus.lines(details, value_ranges=ranges)
    url = reverse(route, args=(case.pk, key)) + (
        "#social-accounts" if surface == "social" else ""
    )
    found = corpus.make_material(
        "record",
        kind,
        key,
        row,
        [],
        label,
        url,
        version=[surface, str(key), str(row.updated_at)],
        value_ranges=ranges,
        suffix=suffix,
        start=start,
        size=size,
    )
    found.locator["record_surface"] = surface
    if surface == "record" and omit_notes:
        found.locator["omit_notes"] = True
    return found


def read_record(case, locator, pk, start, size):
    kind, surface = locator.get("kind"), locator.get("record_surface")
    if (
        kind not in RECORDS
        or surface not in ("record", "social")
        or (surface == "social" and kind != "person")
    ):
        return None
    row = rows(case, surface, kind).filter(pk=pk).first()
    return (
        record_material(
            case,
            surface,
            kind,
            row,
            start,
            size,
            omit_notes=locator.get("omit_notes") is True,
        )
        if row is not None
        else None
    )


def read(
    case,
    source,
    start=0,
    through=None,
    filters=None,
    *,
    chat_scope=False,
    window=WINDOW,
    local=False,
):
    try:
        found = _read(
            case,
            source,
            start,
            through,
            filters,
            chat_scope=chat_scope,
            local=local,
            window=window,
        )
    except OSError:
        # Only a conclusive negative read may retire a passage receipt.
        raise HostedSearchError("search_storage_unavailable") from None
    if found:
        dependencies = defaultdict(set)
        for ref in found.locator.get("dependencies", []):
            dependencies[ref["kind"]].add(ref["id"])
        for kind, ids in dependencies.items():
            originals = scoped_evidence(case, kind).filter(pk__in=ids)
            originals = active_at_cutoff(originals, kind, through)
            if originals.count() != len(ids):
                return None
    return found


def current_upload(case, item, *, local=False):
    """Build the upload only while this receipt still represents the case passage."""
    found = read(case, item.source, item.start, local=local)
    if (
        not found
        or found.locator["version"] != item.version
        or corpus.digest(found.text) != item.digest
        or event_dates(case, item.source, found.locator)
        != (item.event_start, item.event_end)
    ):
        return None
    return (
        item.filename,
        found.text,
        {
            "pub": str(item.available_at.timestamp()),
            "from_at": str(item.event_start.timestamp()),
            "to_at": str(item.event_end.timestamp()),
            "kind": found.locator["kind"],
            "surface": item.source.surface,
        },
    )


def matches_passage(case, item, row):
    return matches_upload(current_upload(case, item), row)


def matches_upload(upload, row):
    """Compare a completed listing with the canonical upload and its search filters."""
    metadata = row.get("metadata")
    size = row.get("file_size")
    if not isinstance(metadata, dict) or type(size) is not int or size < 0:
        raise HostedSearchError("search_response_invalid")
    if upload is None:
        return False
    _, text, expected = upload
    # AI Search normalizes our uploaded timestamp strings to numeric metadata.
    for key in ("pub", "from_at", "to_at"):
        value = metadata.get(key)
        if value != expected[key] and (
            type(value) not in (int, float) or value != float(expected[key])
        ):
            return False
    return (
        size == len(text.encode())
        and metadata.get("surface") == expected["surface"]
        and metadata.get("kind") == expected["kind"]
    )


def kind_label(locator):
    return {
        **annotations.TYPES,
        "report": "Saved analysis",
        "finding": "Finding",
        "passage": "Extracted passage",
        "trip": "Possible trip",
    }.get(locator["surface"], KIND_LABELS.get(locator["kind"], locator["kind"].title()))
