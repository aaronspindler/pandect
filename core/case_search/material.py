"""Read a bounded window and canonical locator directly from the authorized case."""

from collections import Counter, defaultdict
from datetime import datetime

from django.contrib.postgres.aggregates import BoolAnd, BoolOr
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, Now
from django.urls import reverse
from django.utils import timezone

from core.analysis.published import archived_result_ids
from core.evidence.queries import IMPORT_DOCUMENT, active_at_cutoff, scoped_evidence
from core.evidence.source_clocks import message_event_clock
from core.evidence.types import KIND_LABELS, KINDS
from core.evidence_chat import corpus
from core.models import HostedSearchSource
from core.storage import MissingOriginal
from geo.trip_models import VehicleTripSource
from phone.models import ScreenshotMessageContext
from socialmedia.models import SocialAccount

from .cloudflare import HostedSearchError
from .sources import LABELS, dated, sources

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
    )


def message_search_date(case, *, through=None):
    return Coalesce(
        message_event_clock(case, through=through), "collected_at", "created_at"
    )


def event_dates(case, source, locator):
    """Use the same primary date or trip interval as the case's structured filters."""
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
    if surface == "report":
        from core.evidence_chat.analysis_reports import eligible_results

        qs = eligible_results(case).exclude(
            run__operation__in=("evidence_chat", "narrative_relationships")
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
    if surface == "finding":
        return qs.exclude(result__run__operation="narrative_relationships")
    if surface == "passage":
        return qs.exclude(result_id__in=archived_result_ids(case))
    return qs


def messages_timed_by(case, kind, condition):
    clock = scoped_evidence(case, kind).filter(
        condition, pk=OuterRef("time_source_id"), sha256=OuterRef("time_source_sha256")
    )
    return ScreenshotMessageContext.objects.filter(
        Exists(clock), case=case, time_source_kind=kind
    ).values("message_id")


def _archived_screenshot_messages(case, archived_exports):
    """Any verified image can supply the message, but its time source is fixed."""
    regions = corpus.screenshot_regions(case, OuterRef("message_id"))
    contexts = ScreenshotMessageContext.objects.filter(case=case).values("message_id")
    last_image = contexts.filter(
        Exists(regions.filter(image__is_archived=True)),
        ~Exists(regions.filter(image__is_archived=False)),
    )
    # Separate branches let PostgreSQL use semi-joins for each clock type.
    clocks = (
        messages_timed_by(
            case, kind, Q(is_archived=True) | archived_exports.get(kind, Q())
        )
        for kind in KINDS
    )
    return last_image.union(*clocks, all=True)


def imported_inputs(case, *, document_id=None):
    """Select rows from one export for refresh, or all archived exports for coverage."""
    filters = {
        kind: Q(**{document + "__is_archived": True})
        if document_id is None
        else Q(**{document + "_id": document_id})
        for kind, document in IMPORT_DOCUMENT.items()
    }
    # The reader uses only the verified primary export as a dependency.
    filters["text-message"] &= Q(
        communication_context__case=case,
        communication_context__source_document__case=case,
        communication_context__source_sha256=F(
            "communication_context__source_document__sha256"
        ),
    )
    return filters


def source_coverage(case, index):
    """Count each eligible source once, independent of ranked hits or old receipts."""
    sources = HostedSearchSource.objects.filter(
        index=index, source_key=OuterRef("pk")
    ).annotate(
        indexed=BoolOr(Q(hostedsearchitem__status__in=("completed", "check"))),
        pending=BoolOr(Q(hostedsearchitem__status__in=("queued", "recover", "poll"))),
        needs_check=BoolOr(Q(hostedsearchitem__status__in=("error", "check"))),
        state=Case(
            When(unavailable_since_indexing=True, then=Value("unavailable")),
            When(
                Q(dirty=True) | Q(pending=True) | Q(needs_check=True),
                indexed=True,
                then=Value("partial"),
            ),
            When(indexed=True, then=Value("indexed")),
            When(Q(dirty=True) | Q(pending=True), then=Value("pending")),
            default=Value("omitted"),
        ),
    )

    archived_exports = imported_inputs(case)
    archived_exports["text-message"] |= Q(
        pk__in=_archived_screenshot_messages(case, archived_exports)
    )
    imported_results = archived_result_ids(case, archived_inputs=archived_exports)

    def inventory(surface, kind):
        if surface == "attachment":
            # The cutoff query checks the call's export as well as the call itself.
            return rows(case, surface, kind, through=Now())
        qs = rows(case, surface, kind)
        if surface == "report":
            return qs.exclude(pk__in=archived_result_ids(case)).exclude(
                pk__in=imported_results
            )
        if surface in ("finding", "passage"):
            return qs.exclude(result_id__in=imported_results)
        if surface == "trip":
            archived = scoped_evidence(case, "vehicle-location").filter(
                Q(is_archived=True) | archived_exports["vehicle-location"]
            )
            links = VehicleTripSource.objects.filter(
                case=case,
                input__case=case,
                input__generation_id=F("trip__generation_id"),
                input__sha256=F("input__observation__sha256"),
                input__observation__in=archived,
            )
            return qs.exclude(pk__in=links.values("trip_id"))
        if surface == "original" and kind in archived_exports:
            qs = qs.exclude(archived_exports[kind])
        return qs

    # Group in PostgreSQL, including sources still awaiting initial discovery.
    first, *others = (
        inventory(surface, kind)
        .order_by()
        .values(
            category=Value(
                {
                    "attachment": "Call attachment",
                    "passage": "Extraction",
                    "social": "Social account",
                }.get(surface, LABELS.get(kind or surface, "Other"))
            ),
            coverage=Subquery(
                sources.filter(surface=surface, kind=kind).values("state")
            ),
        )
        .annotate(total=Count("pk"))
        for surface, kind in surfaces()
    )
    counts = Counter()
    categories = defaultdict(set)
    undiscovered = "pending" if index.phase < len(surfaces()) else "omitted"
    for row in first.union(*others, all=True).order_by():
        state = row["coverage"] or undiscovered
        counts[state] += row["total"]
        categories[state].add(row["category"])
    categories["indexed"].update(categories["partial"])
    return counts, {key: ", ".join(sorted(names)) for key, names in categories.items()}


def _read(
    case,
    source,
    start=0,
    through=None,
    filters=None,
    *,
    omit_record_notes=False,
    chat_scope=False,
):
    surface, kind = source.surface, source.kind
    qs = rows(case, surface, kind, through).filter(pk=source.source_key)
    if surface in ("report", "finding", "passage"):
        result_field = "pk" if surface == "report" else "result_id"
        links = corpus.inactive_import_links(case, through)
        qs = qs.exclude(Exists(links.filter(finding__result_id=OuterRef(result_field))))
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
            case, source.source_key, start, WINDOW, through=through, strict_storage=True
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
            if record_type := values.get("record_type"):
                # Only a single cited original gives a finding its record type.
                qs = (
                    qs.filter(sources__case=case)
                    .alias(
                        originals=Count("sources__evidence_id", distinct=True),
                        matching_kind=BoolAnd(Q(sources__kind=record_type)),
                    )
                    .filter(originals=1, matching_kind=True)
                )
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
            case, source.source_key, start, WINDOW, through=through
        )
    if surface in ("record", "social"):
        row = qs.first()
        if row is None:
            return None
        return record_material(
            case, surface, kind, row, start, WINDOW, omit_notes=omit_record_notes
        )
    item = corpus.clipped(qs, corpus.body_field(surface, kind), start, WINDOW).first()
    if item is None:
        return None
    found = corpus.material(
        case,
        surface,
        kind,
        item,
        False,
        start,
        WINDOW,
        through=through,
        hosted_metadata=True,
        strict_storage=True,
    )
    if found and filters and surface == "finding":
        if filters.get("record_type") not in (
            None,
            "",
            "finding",
            found.locator["kind"],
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
    suffix = corpus.lines(details)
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
    omit_record_notes=False,
    chat_scope=False,
    warnings=None,
):
    # Indexing has no question cutoff. Check the full set of inputs at delivery,
    # including the export behind a call or an unsampled report member.
    if through is None and (
        source.kind == "text-message"
        or source.surface in ("attachment", "report", "finding", "passage")
    ):
        through = timezone.now()
    try:
        found = _read(
            case,
            source,
            start,
            through,
            filters,
            omit_record_notes=omit_record_notes,
            chat_scope=chat_scope,
        )
    except MissingOriginal:
        if warnings is not None:
            warnings.add("search_original_missing")
        return None
    except OSError:
        # Only a conclusive negative read may retire a passage receipt.
        raise HostedSearchError("search_storage_unavailable") from None
    if found:
        if source.surface in ("report", "finding", "passage"):
            result_id = found.locator["result_id"]
            if corpus.inactive_screenshot_inputs(case, through, [result_id]):
                return None
        dependencies = defaultdict(set)
        for ref in found.locator.get("dependencies", []):
            dependencies[ref["kind"]].add(ref["id"])
        for kind, ids in dependencies.items():
            originals = scoped_evidence(case, kind).filter(pk__in=ids)
            if through:
                originals = active_at_cutoff(originals, kind, through)
            else:
                originals = originals.filter(is_archived=False)
            if originals.count() != len(ids):
                return None
    return found


def current_upload(case, item):
    """Build the upload only while this receipt still represents the case passage."""
    found = read(case, item.source, item.start)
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
    """Compare a completed listing with the canonical upload and its search filters."""
    metadata = row.get("metadata")
    size = row.get("file_size")
    if not isinstance(metadata, dict) or type(size) is not int or size < 0:
        raise HostedSearchError("search_response_invalid")
    upload = current_upload(case, item)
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
        "report": "Saved analysis",
        "finding": "Finding",
        "passage": "Extracted passage",
        "trip": "Possible trip",
    }.get(locator["surface"], KIND_LABELS.get(locator["kind"], locator["kind"].title()))
