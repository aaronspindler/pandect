"""Register canonical source changes transactionally, including whole-case deletion."""

from collections import defaultdict
from itertools import batched

from django.conf import settings
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from cases.models import Case
from core.evidence.types import KINDS
from core.models import ExtractedPassage, HostedSearchIndex, HostedSearchSource
from phone.models import CallEvidenceAttachment

from .entity_labels import entity_label_changed, entity_label_dependents
from .lifecycle import changed, recheck_reply_notes, remove_sources, retire

RECORDS = {
    "people.Person": "person",
    "vehicle.Vehicle": "vehicle",
    "geo.PointOfInterest": "poi",
}
EVIDENCE_KINDS = {model: kind for kind, model in KINDS.items()}
DERIVATIVE_FIELDS = {"title", "collected_at", "observed_at", "occurred_at"}
# The archive workflow handles the status and attribution together.
IGNORED_EVIDENCE_SAVE_FIELDS = {
    "edited_at",
    "is_archived",
    "archive_changed_at",
    "archive_changed_by",
    "language",
}


@receiver(pre_save, sender="people.Person")
@receiver(pre_save, sender="vehicle.Vehicle")
def remember_label(
    sender, instance, raw=False, using=None, update_fields=None, **kwargs
):
    if raw:
        return
    instance._search_label_changed = entity_label_changed(
        instance, using=using, update_fields=update_fields
    )


def remember_evidence_changes(
    sender, instance, raw=False, using=None, update_fields=None, **kwargs
):
    if raw or instance._state.adding:
        return
    deferred = instance.get_deferred_fields()
    fields = [
        field.attname
        for field in sender._meta.concrete_fields
        if not field.primary_key
        and field.attname not in instance.immutable_fields
        and field.name not in IGNORED_EVIDENCE_SAVE_FIELDS
        and field.attname not in deferred
        and (
            update_fields is None
            or field.name in update_fields
            or field.attname in update_fields
        )
    ]
    previous = (
        sender.objects.using(using).filter(pk=instance.pk).values(*fields).first()
        if fields
        else None
    )
    instance._search_evidence_changes = {
        name
        for name, value in (previous or {}).items()
        if getattr(instance, name) != value
    }


@receiver(pre_delete, sender="cases.Case")
def deleting_case(sender, instance, **kwargs):
    for index in HostedSearchIndex.objects.select_for_update().filter(
        case_key=instance.pk, retired=False
    ):
        retire(
            index,
            schedule_cleanup=(
                instance.external_ai_enabled and not settings.PANDECT_AIRGAP
            ),
        )

    # Retained and quarantined indexes have no FK to the deleted case. Leave
    # only their opaque cleanup targets, never local links into case material.
    HostedSearchSource.objects.filter(index__case_key=instance.pk).delete()


def source_identity(sender, instance):
    label = sender._meta.label
    if label == "socialmedia.SocialAccount":
        return instance.person.case_id, "social", "person"
    if label in RECORDS:
        case_id = (
            instance.person.case_id
            if label == "geo.PointOfInterest"
            else instance.case_id
        )
        return case_id, "record", RECORDS[label]
    if label == "phone.CallEvidenceAttachment":
        kind = "phone-call" if instance.phone_call_id else "facetime"
        return instance.case_id, "attachment", kind
    return instance.case_id, "original", EVIDENCE_KINDS[sender]


def source_changed(sender, instance, raw=False, created=False, **kwargs):
    if raw:
        return
    case_id, surface, kind = source_identity(sender, instance)
    if surface == "attachment" and not created:
        return  # Retained attachments are immutable.
    evidence_changes = getattr(instance, "_search_evidence_changes", set())
    if surface == "original" and not (created or evidence_changes):
        return
    # Imports have fixed export-row boundaries and publish with add_sources.
    message = instance if created and kind == "text-message" else None
    if not changed(case_id, surface, kind, [instance.pk], new_message=message):
        return
    if getattr(instance, "_search_label_changed", False) and not created:
        for related_surface, related_kind, queryset in entity_label_dependents(
            instance
        ):
            refresh_dependencies(case_id, related_surface, related_kind, queryset)
    if surface == "original" and not created and evidence_changes & DERIVATIVE_FIELDS:
        # Extracted text and call additions use the original's title and event date.
        passages = ExtractedPassage.objects.filter(
            case_id=case_id, kind=kind, evidence_id=instance.pk
        )
        refresh_dependencies(case_id, "passage", "", passages)
        if kind in ("phone-call", "facetime"):
            relation = "phone_call_id" if kind == "phone-call" else "facetime_id"
            attachments = CallEvidenceAttachment.objects.filter(
                case_id=case_id, **{relation: instance.pk}
            )
            refresh_dependencies(case_id, "attachment", kind, attachments)


class _RemovalBatch:
    def __init__(self):
        self.groups = defaultdict(list)


def delete_with_search_updates(collector):
    """Group only this reviewed cascade's signals inside its deletion transaction."""
    previous = collector.origin
    collector.origin = batch = _RemovalBatch()
    try:
        result = collector.delete()
    finally:
        collector.origin = previous
    for identity, keys in batch.groups.items():
        remove_sources(*identity, keys)
    return result


def _removed(origin, case_id, surface, kind, pk):
    if isinstance(origin, _RemovalBatch):
        origin.groups[case_id, surface, kind].append(pk)
    else:
        remove_sources(case_id, surface, kind, [pk])


def original_removed(sender, instance, origin=None, **kwargs):
    if isinstance(origin, Case):
        return
    _removed(origin, *source_identity(sender, instance), instance.pk)


def refresh_dependencies(case_id, surface, kind, queryset):
    keys = queryset.values_list("pk", flat=True).iterator(chunk_size=500)
    for ids in batched(keys, 500, strict=False):
        changed(case_id, surface, kind, ids)


for model in EVIDENCE_KINDS:
    pre_save.connect(remember_evidence_changes, sender=model)


for model in (
    *EVIDENCE_KINDS,
    *RECORDS,
    "phone.CallEvidenceAttachment",
    "socialmedia.SocialAccount",
):
    post_save.connect(source_changed, sender=model)
    post_delete.connect(original_removed, sender=model)


@receiver(post_delete, sender="core.AnalysisResult")
@receiver(post_delete, sender="geo.VehicleTrip")
@receiver(post_delete, sender="core.AnalysisFinding")
@receiver(post_delete, sender="core.ExtractedPassage")
def derived_removed(sender, instance, origin=None, **kwargs):
    if isinstance(origin, Case):
        return
    surface = {
        "extractedpassage": "passage",
        "analysisfinding": "finding",
        "analysisresult": "report",
        "vehicletrip": "trip",
    }[sender._meta.model_name]
    _removed(
        origin,
        instance.case_id,
        surface,
        "possible-trip" if surface == "trip" else "",
        instance.pk,
    )


@receiver(post_save, sender="core.ImportantNote")
def note_saved(sender, instance, raw=False, **kwargs):
    if not raw:
        changed(instance.item.case_id, "note", "", [instance.pk])


@receiver(post_delete, sender="core.ImportantNote")
def note_deleted(sender, instance, origin=None, **kwargs):
    if not isinstance(origin, Case):
        _removed(origin, instance.item.case_id, "note", "", instance.pk)


@receiver(post_save, sender="core.AnalysisReview")
def review_saved(sender, instance, raw=False, **kwargs):
    if raw:
        return
    if instance.comment.strip():
        changed(instance.case_id, "review", "", [instance.pk])
    else:
        recheck_reply_notes(instance.case_id)


@receiver(post_delete, sender="core.AnalysisReview")
def review_deleted(sender, instance, origin=None, **kwargs):
    if not isinstance(origin, Case):
        _removed(origin, instance.case_id, "review", "", instance.pk)


@receiver(post_save, sender=Case)
def case_description_saved(
    sender, instance, raw=False, created=False, update_fields=None, **kwargs
):
    if (
        raw
        or created
        or (update_fields and not {"name", "description"}.intersection(update_fields))
    ):
        return
    if instance.description:
        changed(instance.pk, "case", "", [instance.pk])
    elif HostedSearchIndex.objects.filter(
        case_key=instance.pk, retired=False, hostedsearchsource__surface="case"
    ).exists():
        remove_sources(instance.pk, "case", "", [instance.pk])
    else:
        recheck_reply_notes(instance.pk)
