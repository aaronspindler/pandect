"""Preserve imported investigator attribution without granting account access."""

from itertools import batched
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils.crypto import salted_hmac

from accounts.models import HistoricalActor


def export_actor(user, case, *, reserved_keys=()):
    if user.is_historical_actor:
        history = getattr(user, "historical_attribution", None)
        if history is None or history.case_id != case.pk:
            raise ValueError("An imported author belongs to another case.")
        return {"key": str(history.source_key), "label": history.label}
    # A restore to the same installation can retain a prior export key for
    # this account. Keep that inert author separate from current activity.
    identity = f"{case.pk}:{user.pk}"
    for attempt in range(len(reserved_keys) + 1):
        key = salted_hmac(
            "pandect.case_transfer.actor",
            f"{identity}:{attempt}" if attempt else identity,
            algorithm="sha256",
        ).digest()[:16]
        source_key = str(UUID(bytes=key, version=4))
        if source_key not in reserved_keys:
            return {"key": source_key, "label": user.get_username()}
    raise ValueError("Cannot assign a distinct author key.")


def actor_records(actors):
    """Return validated source author keys and labels in wire form."""
    if not isinstance(actors, list):
        raise ValueError("Imported author records are invalid.")
    records = {}
    for actor in actors:
        if not isinstance(actor, dict) or set(actor) != {"key", "label"}:
            raise ValueError("An imported author record is invalid.")
        key, label = actor["key"], actor["label"]
        if not isinstance(key, str) or str(UUID(key)) != key or key in records:
            raise ValueError("An imported author key is invalid or duplicated.")
        if (
            not isinstance(label, str)
            or not label
            or len(label) > HistoricalActor._meta.get_field("label").max_length
            or label != label.strip()
            or not label.isprintable()
        ):
            raise ValueError("An imported author label is invalid.")
        records[key] = label
    return records


@transaction.atomic
def import_actors(case, actors):
    records = actor_records(actors)
    users_model = get_user_model()
    users = []
    for _ in records:
        user = users_model(
            username=f"case-history:{uuid4().hex}",
            is_historical_actor=True,
            is_active=False,
        )
        user.set_unusable_password()
        users.append(user)
    users_model.objects.bulk_create(users, batch_size=500)
    HistoricalActor.objects.bulk_create(
        [
            HistoricalActor(case=case, user=user, source_key=key, label=label)
            for user, (key, label) in zip(users, records.items(), strict=True)
        ],
        batch_size=500,
    )
    return dict(zip(records, (user.pk for user in users), strict=True))


def delete_unused_actors(user_ids, *, using):
    """Remove only inert identities with no foreign references after case deletion."""
    users_model = get_user_model()
    relations = [
        relation
        for relation in users_model._meta.get_fields(include_hidden=True)
        if relation.auto_created and (relation.one_to_many or relation.one_to_one)
    ]
    for batch in batched(user_ids, 500, strict=False):
        pending = set(batch)
        for relation in relations:
            if not pending:
                break
            field = relation.field.attname
            references = (
                relation.related_model._base_manager.using(using)
                .filter(**{f"{field}__in": pending})
                .values_list(field, flat=True)
            )
            pending.difference_update(references.iterator())
        if pending:
            users_model.objects.using(using).filter(
                pk__in=pending, is_historical_actor=True
            ).delete()
