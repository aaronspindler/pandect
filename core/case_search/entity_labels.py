"""Locate the search material that uses a person or vehicle display label."""

from django.db.models import Q
from django.db.models.expressions import RawSQL

from core.analysis.published import successful_results
from core.evidence.queries import scoped_evidence
from core.evidence.types import CALL_KINDS, COMMUNICATION_KINDS
from people.models import Person
from phone.analysis.saved_timing import INLINE_MEMBERS
from vehicle.models import Vehicle

LABEL_FIELDS = {
    Person: ("first_name", "last_name", "email", "phone_number"),
    Vehicle: ("make", "model", "year", "license_plate", "vin"),
}


def entity_label_changed(instance, *, using, update_fields):
    fields = LABEL_FIELDS[type(instance)]
    if instance._state.adding or (
        update_fields is not None and not update_fields.intersection(fields)
    ):
        return False
    previous = (
        type(instance).objects.using(using).only(*fields).filter(pk=instance.pk).first()
    )
    if previous is None:
        return False
    old_label = str(previous)
    if update_fields is None:
        return str(instance) != old_label
    for field in fields:
        if field in update_fields:
            setattr(previous, field, getattr(instance, field))
    return str(previous) != old_label


def _timing_reports_with_names(case, messages):
    # Inline timing reports render current participant labels. Large timing
    # reports render generic text and need no name-driven refresh.
    sql, params = (
        messages.filter(recipient__isnull=False)
        .order_by()
        .values("id", "sha256")
        .query.sql_with_params()
    )
    runs = RawSQL(
        f"""
        SELECT r.id
          FROM core_analysisrun r
         WHERE r.case_id = %s AND r.operation = 'comm_patterns'
           AND EXISTS (
                SELECT 1
                  FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof(r.inputs) = 'array' THEN
                             CASE WHEN jsonb_array_length(r.inputs) <= %s
                                  THEN r.inputs END
                        END
                       ) AS member
                  JOIN ({sql}) AS message
                    ON message.id = CASE
                         WHEN pg_input_is_valid(member->>'evidence_id', 'uuid')
                         THEN (member->>'evidence_id')::uuid END
                   AND message.sha256 = member->>'sha256'
                 WHERE member->>'kind' = 'text-message'
                   AND member->>'attachment_id' IS NULL
                   AND member->>'result_id' IS NULL
           )
        """,
        (case.pk, INLINE_MEMBERS, *params),
    )
    return successful_results(case).filter(run_id__in=runs)


def entity_label_dependents(instance):
    case = instance.case
    if isinstance(instance, Person):
        for kind in COMMUNICATION_KINDS:
            matching = scoped_evidence(case, kind).filter(
                Q(sender=instance) | Q(recipient=instance), is_archived=False
            )
            if kind in CALL_KINDS:
                # Imported calls render the labels from their source export.
                matching = matching.filter(import_row__isnull=True)
            yield "original", kind, matching
            if kind == "text-message":
                yield "report", "", _timing_reports_with_names(case, matching)
        yield (
            "original",
            "person-location",
            scoped_evidence(case, "person-location").filter(
                person=instance, is_archived=False
            ),
        )
        yield "record", "poi", instance.points_of_interest.all()
        yield "social", "person", instance.social_accounts.all()
    else:
        from geo.trip_citations import citation_trips

        yield (
            "original",
            "vehicle-location",
            scoped_evidence(case, "vehicle-location").filter(
                vehicle=instance, is_archived=False
            ),
        )
        yield "trip", "possible-trip", citation_trips(case).filter(vehicle=instance)
