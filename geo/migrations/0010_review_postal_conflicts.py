from django.db import migrations
from django.db.models import Exists, F, OuterRef, Q


def review_postal_conflicts(apps, schema_editor):
    assessment = apps.get_model("geo", "TripAddressAssessment")
    source = apps.get_model("geo", "TripAddressAssessmentSource")
    db = schema_editor.connection.alias
    assessments = assessment.objects.using(db)
    newer = assessments.filter(
        case_id=OuterRef("case_id"),
        lookup_id=OuterRef("lookup_id"),
        finding_index=OuterRef("finding_index"),
    ).filter(
        Q(created_at__gt=OuterRef("created_at"))
        | Q(created_at=OuterRef("created_at"), pk__gt=OuterRef("pk"))
    )
    previous = (
        assessments.filter(
            case_id=F("lookup__case_id"),
            case_id__exact=F("lookup__run__case_id"),
            method_version="trip-address.1",
            outcome="clear",
            reason="postal_checked",
            details__register_postal_code=F("details__original_postal_code"),
        )
        .exclude(details__candidate_postal_code=F("details__register_postal_code"))
        .filter(~Exists(newer))
    )
    for prior in previous.iterator(chunk_size=100):
        # Publish a new assessment so the original result and review stay intact.
        corrected = assessments.create(
            case_id=prior.case_id,
            lookup_id=prior.lookup_id,
            finding_index=prior.finding_index,
            method_version="trip-address.2",
            register_revision=prior.register_revision,
            outcome="flagged",
            reason="postal_disagrees",
            position=prior.position,
            attribution=prior.attribution,
            details=prior.details,
        )
        links = source.objects.using(db).filter(
            assessment=prior, case_id=prior.case_id, observation__case_id=prior.case_id
        )
        source.objects.using(db).bulk_create(
            [
                source(assessment=corrected, case_id=prior.case_id, **values)
                for values in links.values("observation_id", "sha256")
            ]
        )


class Migration(migrations.Migration):
    dependencies = [("geo", "0009_trip_address_assessments")]
    operations = [
        migrations.RunPython(review_postal_conflicts, migrations.RunPython.noop)
    ]
