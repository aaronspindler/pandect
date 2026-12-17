"""Live, case-scoped selections. Search rows point to the canonical readers."""

from dataclasses import dataclass

from django.db.models import Case, CharField, F, Func, Q, Value, When
from django.db.models.functions import Coalesce, Concat, NullIf, Trim

from core.analysis.catalogue import finding_queryset
from core.evidence.queries import scoped_evidence
from core.evidence.source_clocks import timestamp_fields
from core.evidence.types import KIND_LABELS, KINDS
from geo.models import PointOfInterest
from people.models import Person
from vehicle.models import Vehicle

LABELS = {
    **KIND_LABELS,
    "person": "Person",
    "vehicle": "Vehicle",
    "poi": "Point of interest",
    "possible-trip": "Possible trip",
    "report": "Saved analysis",
    "finding": "Finding",
    "note": "Investigator note",
    "review": "Review reason",
    "case": "Case details",
}
TYPE_CHOICES = tuple(LABELS.items())


# Person.__str__ strips each component independently, including Unicode
# whitespace. The candidate query must retain every rendered full name.
_NAME_WHITESPACE = "".join(chr(cp) for cp in range(0x3001) if chr(cp).isspace())


def name(prefix=""):
    def field(key):
        return F(prefix + key)

    def part(key):
        return Func(
            field(key),
            Value(_NAME_WHITESPACE),
            function="btrim",
            output_field=CharField(),
        )

    return Coalesce(
        NullIf(
            Trim(Concat(part("first_name"), Value(" "), part("last_name"))), Value("")
        ),
        NullIf(field("email"), Value("")),
        field("phone_number"),
        output_field=CharField(),
    )


def vehicle_name(prefix=""):
    return Coalesce(
        NullIf(
            Trim(Concat(F(prefix + "make"), Value(" "), F(prefix + "model"))), Value("")
        ),
        NullIf(F(prefix + "license_plate"), Value("")),
        F(prefix + "vin"),
        output_field=CharField(),
    )


@dataclass
class Source:
    queryset: object
    title: object
    date_fields: tuple


def original_date_fields(kind):
    return (*timestamp_fields(kind, "all"), ("created_at", "Added"))


def sources(case, kind):
    if kind in KINDS:
        qs = scoped_evidence(case, kind).filter(is_archived=False)
        return Source(qs, F("title"), original_date_fields(kind))
    if kind == "finding":
        return Source(
            finding_queryset(case, {}, include_search_details=True),
            F("label"),
            (("result__run__created_at", "Analysis requested"),),
        )
    dates = (("created_at", "Added"),)
    if kind == "person":
        return Source(
            Person.objects.filter(case=case),
            name(),
            dates,
        )
    if kind == "vehicle":
        return Source(
            Vehicle.objects.filter(case=case),
            vehicle_name(),
            dates,
        )
    qs = PointOfInterest.objects.filter(person__case=case)
    label = Case(
        When(kind="custom", then="custom_label"),
        When(kind="home", then=Value("Home")),
        default=Value("Work"),
        output_field=CharField(),
    )
    return Source(qs, Concat(label, Value(" · "), name("person__")), dates)


def dated(source, start=None, end=None):
    dates = source.date_fields
    date = (
        F(dates[0][0]) if len(dates) == 1 else Coalesce(*(field for field, _ in dates))
    )
    qs = source.queryset.annotate(hit_date=date, hit_title=source.title)
    if start or end:
        # Compare the first available date using its own column so timestamp
        # indexes remain usable. Later dates only apply when earlier ones lack data.
        preferred = Q()
        bounds = Q(pk__in=[])
        for field, _ in dates:
            limits = {}
            if start:
                limits[f"{field}__gte"] = start
            if end:
                limits[f"{field}__lt"] = end
            bounds |= preferred & Q(**limits)
            preferred &= Q(**{f"{field}__isnull": True})
        qs = qs.filter(bounds)
    return qs
