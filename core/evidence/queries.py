"""One same-case evidence boundary for readers, search, reports and workers."""

import re
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from itertools import batched, pairwise

from django.core.exceptions import ValidationError
from django.db.models import CharField, Count, F, Func, Q, Value
from django.http import Http404
from django.utils import timezone

from core.evidence.types import CALL_KINDS, FILE_KINDS, KINDS
from geo.models import PersonLocationEvidence, VehicleLocationEvidence
from people.models import Person
from phone.models import CallEvidence, CommunicationEvidence, TextMessageEvidence

_DIRECT_MESSAGE_DESTINATION = Q(
    group_source__isnull=True, recipient__case_id=F("case_id")
)
_MESSAGE_RECORDING_SCOPE = Q(voice_note__isnull=True) | Q(
    voice_note__case_id=F("case_id")
)
IMPORT_DOCUMENT = {
    **dict.fromkeys(CALL_KINDS, "import_row__batch__document"),
    "vehicle-location": "import_batch__document",
    "text-message": "communication_context__source_document",
}


def ranked_originals(querysets, excerpts):
    """Recheck eligible originals in search order, including multi-source findings."""
    for batch in batched(excerpts, 50, strict=False):
        ids = defaultdict(list)
        for kind, key in batch:
            if kind in querysets:
                ids[kind].append(key)
        eligible = {}
        for kind, keys in ids.items():
            for item in querysets[kind].filter(pk__in=keys).order_by():
                pk = item["id"] if isinstance(item, dict) else item.pk
                eligible[kind, str(pk)] = item
        for key in batch:
            if key in eligible:
                yield key[0], eligible[key]


def same_case_evidence(queryset):
    """Exclude inconsistent related records; callers still authorize case access."""
    model = queryset.model
    if issubclass(model, CallEvidence):
        queryset = queryset.filter(
            Q(
                import_row__isnull=True,
                sender__case_id=F("case_id"),
                recipient__case_id=F("case_id"),
            )
            | (
                Q(
                    import_row__kind=model.communication_kind,
                    import_row__batch__case_id=F("case_id"),
                    import_row__batch__source__case_id=F("case_id"),
                    import_row__batch__document__case_id=F("case_id"),
                    import_row__batch__document__sha256=F(
                        "import_row__batch__source_sha256"
                    ),
                )
                & (Q(sender__isnull=True) | Q(sender__case_id=F("case_id")))
                & (Q(recipient__isnull=True) | Q(recipient__case_id=F("case_id")))
            )
        )
    elif issubclass(model, TextMessageEvidence):
        queryset = queryset.filter(
            _MESSAGE_RECORDING_SCOPE, sender__case_id=F("case_id")
        ).filter(
            _DIRECT_MESSAGE_DESTINATION
            | Q(
                recipient__isnull=True,
                group_source__case_id=F("case_id"),
                communication_context__case_id=F("case_id"),
                communication_context__source_document_id=F("group_source_id"),
                communication_context__source_sha256=F("group_source__sha256"),
            )
        )
    elif issubclass(model, PersonLocationEvidence):
        queryset = queryset.filter(person__case_id=F("case_id"))
    elif issubclass(model, VehicleLocationEvidence):
        queryset = queryset.filter(vehicle__case_id=F("case_id")).filter(
            Q(import_batch__isnull=True)
            | Q(
                import_batch__case_id=F("case_id"),
                import_batch__document__case_id=F("case_id"),
            )
        )
    return queryset


def scoped_evidence(case, kind):
    try:
        model = KINDS[kind]
    except KeyError:
        raise Http404("Evidence not found.") from None
    return same_case_evidence(model.objects.filter(case=case))


def inactive_at_cutoff(kind, through):
    """An archived original or export is unavailable even without a time limit."""
    inactive = Q(is_archived=True)
    if through:
        inactive |= Q(created_at__gt=through) | Q(archive_changed_at__gt=through)
        if kind == "text-message":
            inactive |= Q(communication_context__created_at__gt=through)
    if document := IMPORT_DOCUMENT.get(kind):
        inactive |= Q(**{document + "__is_archived": True})
        if through:
            inactive |= Q(**{document + "__created_at__gt": through}) | Q(
                **{document + "__archive_changed_at__gt": through}
            )
    return inactive


def active_at_cutoff(rows, kind, through):
    """Exclude late additions and restorations, including the source export."""
    return rows.exclude(inactive_at_cutoff(kind, through))


def scoped_direct_messages(case):
    return TextMessageEvidence.objects.filter(
        _DIRECT_MESSAGE_DESTINATION,
        _MESSAGE_RECORDING_SCOPE,
        case=case,
        sender__case_id=F("case_id"),
    )


def text_sha256(field):
    """Hash stored text as UTF-8 without loading the full value into Python."""
    return Func(
        Func(Func(F(field), Value("UTF8"), function="convert_to"), function="sha256"),
        Value("hex"),
        function="encode",
        output_field=CharField(),
    )


def offset_change(early, late, zone):
    """Find the first second with a new UTC offset across one clock change."""
    before = early.astimezone(zone).utcoffset()
    while (seconds := (late - early) // timedelta(seconds=1)) > 1:
        middle = early + timedelta(seconds=seconds // 2)
        if middle.astimezone(zone).utcoffset() == before:
            early = middle
        else:
            late = middle
    return late


def _date_intervals(start, stop, zone):
    """UTC intervals for local dates in [start, stop), with optional open ends."""
    cuts = set()
    for boundary in (start, stop):
        if boundary is None:
            continue
        midnight = datetime.combine(boundary, time.min, zone)
        early, late = sorted(
            midnight.replace(fold=fold).astimezone(UTC) for fold in (0, 1)
        )
        cuts.update((early, late))
        if early != late:
            # A clock change skipped or repeated midnight. The date can also
            # change at the transition itself, between the two UTC candidates.
            cuts.add(offset_change(early, late, zone))
    if start is None:
        yield None, min(cuts)
    for left, right in pairwise(sorted(cuts)):
        day = left.astimezone(zone).date()
        if (start is None or start <= day) and (stop is None or day < stop):
            yield left, right
    if stop is None:
        yield max(cuts), None


def local_day_intervals(day, zone):
    """Return the UTC intervals whose local date is day, including split days."""
    return list(_date_intervals(day, day + timedelta(days=1), zone))


def in_intervals(field, intervals):
    """Match timestamps in any half-open interval. A skipped date has none."""
    bounds = Q(pk__in=[])
    for start, end in intervals:
        if start is None:
            bounds |= Q(**{field + "__lt": end})
        elif end is None:
            bounds |= Q(**{field + "__gte": start})
        else:
            bounds |= Q(**{field + "__gte": start, field + "__lt": end})
    return bounds


def local_date_range(field, *, start=None, end=None, zone=None):
    """Use the displayed timezone rules and indexable UTC timestamp bounds."""
    if start is None and end is None:
        return Q()
    # Midnight at the calendar limits can overflow during conversion to UTC.
    if start == date.min:
        start = None
    stop = end + timedelta(days=1) if end and end < date.max else None
    if start is None and stop is None:
        return Q(**{field + "__isnull": False})
    return in_intervals(
        field, _date_intervals(start, stop, zone or timezone.get_current_timezone())
    )


def evidence_counts_by_type(case, *, archived):
    """Count visible evidence by type, including empty types, in one query."""
    queries = []
    for kind in KINDS:
        records = scoped_evidence(case, kind)
        if archived is not None:
            records = records.filter(is_archived=archived)
        queries.append(
            records.order_by()
            .annotate(kind=Value(kind))
            .values("kind")
            .annotate(total=Count("*"))
            .values_list("kind", "total")
        )
    return dict(queries[0].union(*queries[1:], all=True).order_by())


def matching_checksum(queryset, checksum):
    if not re.fullmatch(r"[0-9a-f]{64}", checksum):
        return queryset.none()
    # The schema only permits lowercase digests. Use the existing Upper index
    # from case search for equality against the canonical input.
    return queryset.filter(sha256__iexact=checksum)


def duplicate_matches(case, sha256):
    """Find exact file or captured-text matches among active originals."""
    queries = [
        matching_checksum(scoped_evidence(case, kind), sha256)
        .filter(is_archived=False)
        .order_by()
        .annotate(kind=Value(kind, output_field=CharField()))
        .values("id", "title", "kind", "is_archived", "created_at")
        for kind in (*FILE_KINDS, "text")
    ]
    return (
        queries[0].union(*queries[1:], all=True).order_by("-created_at", "kind", "id")
    )


def get_evidence(case, kind, evidence_id, *, lock=False, identity_only=False):
    queryset = scoped_evidence(case, kind)
    if identity_only:
        queryset = queryset.only("pk", "is_archived")
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    try:
        return queryset.get(pk=evidence_id)
    except KINDS[kind].DoesNotExist, ValueError:
        raise Http404("Evidence not found.") from None


def selected_person(case, value):
    """A supplied person filter must name a person in the authorized case."""
    if not value:
        return None
    try:
        return Person.objects.get(case=case, pk=value)
    except Person.DoesNotExist, ValueError, ValidationError:
        raise Http404("Person not found.") from None


def person_evidence(queryset, person):
    """Explicit relationships only; name/contact matches never imply identity."""
    queryset = same_case_evidence(queryset).filter(case_id=person.case_id)
    if issubclass(queryset.model, CommunicationEvidence):
        return queryset.filter(Q(sender=person) | Q(recipient=person))
    if issubclass(queryset.model, PersonLocationEvidence):
        return queryset.filter(person=person)
    if queryset.model is KINDS["document"]:
        from document.models import TravelManifest

        manifests = TravelManifest.objects.filter(
            case_id=person.case_id,
            document__case_id=person.case_id,
            source_sha256=F("document__sha256"),
            links__person=person,
        )
        return queryset.filter(pk__in=manifests.values("document_id"))
    return queryset.none()
