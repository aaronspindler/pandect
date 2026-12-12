"""Check the scope of an ORM deletion before exposing or applying its cascade."""

import logging
from collections import defaultdict
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from hashlib import sha256
from itertools import batched

from django.contrib.auth import get_user_model
from django.db import connection, router, transaction
from django.db.models import Count, F, FileField, Q, QuerySet
from django.db.models.deletion import Collector, ProtectedError, RestrictedError
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from accounts.verification import has_verified_email
from core.storage import case_storage_key
from core.task_delivery import task
from core.usage_budget import CapacityLock, lock_capacity, reserve

from .models import Case, CaseActivity
from .transfer_attribution import delete_unused_actors

logger = logging.getLogger("pandect.cases")

CASCADE_CONFLICT = (
    "Related records have inconsistent case links. "
    "Ask an operator to review them before deleting this record."
)
CASE_DELETION_WEB_ROWS = 1000
CASE_DELETION_WORKER_ROWS = 100_000
CASE_MAINTENANCE_WORKER_LOCK = 720195610911856057
CASE_DELETION_RETRY_AFTER = timedelta(minutes=45)
CASE_DELETION_BUSY = "Case maintenance is busy. Try again later."
CASE_DELETION_MESSAGES = {
    "blocked": CASCADE_CONFLICT,
    "changed": (
        "The case changed before deletion. Review the current inventory again."
    ),
    "limit": (
        "This case exceeds the worker's safe deletion limit. Ask an operator for help."
    ),
    "access": (
        "The owner's account could not authorize deletion. Verify access and retry."
    ),
    "interrupted": "Case deletion stopped before it committed. Review the case first.",
}

CASE_PATHS = {
    "core.analysisreportindex": ("result__case_id", "result__run__case_id"),
    "cases.case": ("pk",),
    "text.writtenattribution": ("case_id", "person__case_id"),
    "core.chatanalysisproposal": (
        "parent__case_id",
        "parent__chat__case_id",
        "document__case_id",
    ),
    "core.extractionreuse": ("case_id", "run__case_id"),
    "core.chatturn": ("case_id", "chat__case_id"),
    "core.chatselectionmember": ("turn__case_id", "turn__chat__case_id"),
    "core.chatsource": ("case_id", "turn__case_id", "turn__chat__case_id"),
    "core.chatmatch": (
        "case_id",
        "turn__case_id",
        "source__case_id",
        "source__turn__case_id",
    ),
    "core.importantnote": ("item__case_id",),
    "core.hostedsearchrefreshresult": (
        "refresh__index__case_key",
        "result__case_id",
    ),
    "geo.pointofinterest": ("person__case_id",),
    "geo.tripaddressassessment": ("case_id", "lookup__case_id", "lookup__run__case_id"),
    "geo.tripaddressassessmentsource": (
        "case_id",
        "assessment__case_id",
        "assessment__lookup__case_id",
        "assessment__lookup__run__case_id",
        "observation__case_id",
        "observation__vehicle__case_id",
    ),
    "geo.vehiclelocationgpslink": (
        "case_id",
        "document__case_id",
        "observation__case_id",
        "observation__vehicle__case_id",
        "observation__import_batch__case_id",
        "observation__import_batch__document__case_id",
    ),
    "geo.vehiclelocationimportrow": ("batch__case_id",),
    "phone.callhistoryimport": ("case_id", "source__case_id", "document__case_id"),
    "phone.callhistoryrow": (
        "batch__case_id",
        "batch__source__case_id",
        "batch__document__case_id",
    ),
    "phone.callpersonlink": (
        "row__batch__case_id",
        "row__batch__source__case_id",
        "row__batch__document__case_id",
        "person__case_id",
    ),
    "phone.dailyconversationreport": ("case_id", "pair__case_id"),
    "phone.conversationgrouping": (
        "case_id",
        "batch__case_id",
        "first_person__case_id",
        "second_person__case_id",
    ),
    "phone.conversationgroupingrequest": (
        "case_id",
        "batch__case_id",
        "grouping__case_id",
    ),
    "phone.conversationmessagegroup": (
        "case_id",
        "sender__case_id",
        "recipient__case_id",
    ),
    "phone.conversationmessagemembership": ("group__case_id", "message__case_id"),
    "phone.conversationsession": ("case_id", "grouping__case_id"),
    "phone.communicationcontext": (
        "case_id",
        "message__case_id",
        "source_document__case_id",
    ),
    "phone.instagramsource": ("thread__case_id", "document__case_id"),
    "phone.instagramstagedfile": ("case_id", "review__case_id"),
    "phone.messageimageattachment": (
        "context__case_id",
        "context__source_document__case_id",
        "context__message__case_id",
    ),
    "phone.messageimportfile": (
        "case_id",
        "preview__case_id",
        "source_document__case_id",
    ),
    "phone.conversationsessionmember": (
        "case_id",
        "session__case_id",
        "message__case_id",
    ),
    "phone.screenshotimportreview": ("run__case_id",),
    "phone.screenshotmessagecontext": ("case_id", "message__case_id"),
    "phone.screenshotmessagesource": ("case_id", "message__case_id", "image__case_id"),
    "socialmedia.socialaccount": ("person__case_id",),
    "socialmedia.sherlockscan": ("person__case_id",),
    "socialmedia.sherlockcandidate": ("person__case_id",),
    "socialmedia.sherlocksiteresult": ("scan__person__case_id",),
    "socialmedia.sherlockreview": (
        "candidate__person__case_id",
        "scan__person__case_id",
    ),
}


class CaseDeletionBlocked(Exception):
    pass


class CaseDeletionTooLarge(Exception):
    pass


class CaseDeletionBusy(Exception):
    pass


class BoundedCaseCollector:
    """Check the row budget before Django materializes each related queryset."""

    def __init__(self, *args, row_limit, **kwargs):
        super().__init__(*args, **kwargs)
        self.rows_left = row_limit

    def reserve(self, count):
        self.rows_left -= count
        if self.rows_left < 0:
            raise CaseDeletionTooLarge

    def check_rows(self, rows):
        self.reserve(rows.values("pk")[: self.rows_left + 1].count())

    def related_objects(self, related_model, related_fields, objs):
        rows = super().related_objects(related_model, related_fields, objs)
        self.check_rows(rows)
        return rows


def deletion_records(rows, *extra_fields):
    """Retain identities, relationship keys, and original storage keys for hooks."""
    fields = [
        field.attname
        for field in rows.model._meta.concrete_fields
        if field.primary_key or field.is_relation or isinstance(field, FileField)
    ]
    if rows.model._meta.label_lower == "phone.instagramstagedfile":
        # The cleanup hook also needs the key reserved before publication.
        fields.append("permanent_key")
    return rows.only(*fields, *extra_fields)


class BoundedCaseDelete(BoundedCaseCollector, Collector):
    def related_objects(self, related_model, related_fields, objs):
        rows = super().related_objects(related_model, related_fields, objs)
        return deletion_records(rows)


def deletion_inventory(salt, target, groups):
    """Count and bind the exact reviewed rows without retaining them in memory."""
    digest = sha256(repr(target).encode())
    counts = {}
    for label, records, fields in groups:
        digest.update(label.encode())
        count = 0
        rows = records.order_by("pk").values_list("pk", *fields)
        for row in rows.iterator():
            digest.update(repr(row).encode())
            count += 1
        counts[label] = count
    return counts, salted_hmac(salt, digest.digest(), algorithm="sha256").hexdigest()


def case_deletion_review(case):
    from core.evidence.types import KINDS
    from core.models import ChatTurn, EvidenceChat, ImportantItem, ImportantNote
    from geo.models import PointOfInterest
    from phone.instagram_models import InstagramReview, InstagramStagedFile
    from socialmedia.models import SocialAccount

    # Committed revisions cover the large collections, including same-size
    # replacements. A background job starting does not change the inventory.
    # The joined activity row may predate a wait for the case lock.
    versions = CaseActivity.objects.get(case_id=case.pk).versions()
    versions.pop("work")
    evidence = [
        model.objects.filter(case=case).aggregate(
            active=Count("pk", filter=Q(is_archived=False)),
            archived=Count("pk", filter=Q(is_archived=True)),
        )
        for model in KINDS.values()
    ]
    counts = {
        "people_count": case.people.count(),
        "vehicles_count": case.vehicles.count(),
        "social_account_count": SocialAccount.objects.filter(person__case=case).count(),
        "active_evidence_count": sum(item["active"] for item in evidence),
        "archived_evidence_count": sum(item["archived"] for item in evidence),
        "important_item_count": ImportantItem.objects.filter(case=case).count(),
        "important_note_count": ImportantNote.objects.filter(item__case=case).count(),
    }
    pending = case.invitations.filter(
        accepted_at__isnull=True, revoked_at__isnull=True, expires_at__gt=timezone.now()
    )
    # Queuing itself changes updated_at. Bind the reviewed case details instead.
    other, revision = deletion_inventory(
        "cases.deletion",
        (case.pk, case.owner_id, case.name, case.description, counts, versions),
        (
            ("collaborator_count", case.memberships, ("user_id", "role")),
            ("pending_invitation_count", pending, ("role", "expires_at")),
            (
                "poi_count",
                PointOfInterest.objects.filter(person__case=case),
                ("updated_at",),
            ),
            ("chat_count", EvidenceChat.objects.filter(case=case), ()),
            ("turn_count", ChatTurn.objects.filter(case=case), ("status",)),
            (
                "import_review_count",
                InstagramReview.objects.filter(
                    case=case, state__in=("draft", "queued", "failed")
                ),
                ("state",),
            ),
            (
                "staged_file_count",
                InstagramStagedFile.objects.filter(case=case),
                ("review_id", "ready", "sha256"),
            ),
        ),
    )
    return counts | other, revision


def pending_case_deletions():
    return Case.objects.filter(
        deletion_requested_at__gt=timezone.now() - CASE_DELETION_RETRY_AFTER
    )


@contextmanager
def maintenance_worker_slot():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_try_advisory_lock(%s)", [CASE_MAINTENANCE_WORKER_LOCK]
        )
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s)", [CASE_MAINTENANCE_WORKER_LOCK]
                )


@transaction.atomic
def queue_case_deletion(case, revision):
    from .transfer import pending_import_work

    lock_capacity(CapacityLock.CASE_MAINTENANCE)
    if pending_case_deletions().exists() or pending_import_work().exists():
        raise CaseDeletionBusy
    if not reserve(
        "case-deletion", case.owner_id, limit=2, window=timedelta(days=1)
    ) or not reserve(
        "case-deletion", "installation", limit=8, window=timedelta(days=1)
    ):
        raise CaseDeletionBusy
    case.deletion_requested_at = timezone.now()
    case.deletion_error = ""
    case.save(update_fields=("deletion_requested_at", "deletion_error"))
    transaction.on_commit(
        partial(logger.info, "event=case_deletion_requested target=Case/%s", case.pk)
    )
    finish_case_deletion.enqueue(
        str(case.pk), case.deletion_requested_at.isoformat(), revision
    )


@task(queue_name="analysis", log_target=("Case", "case_id"))
def finish_case_deletion(case_id, requested_at, revision=""):
    with maintenance_worker_slot() as acquired:
        if acquired:
            _finish_case_deletion(case_id, requested_at, revision)
        elif (
            pending_case_deletions()
            .filter(pk=case_id, deletion_requested_at=requested_at)
            .exists()
        ):
            finish_case_deletion.using(
                run_after=timezone.now() + timedelta(minutes=2)
            ).enqueue(case_id, requested_at, revision)


def _finish_case_deletion(case_id, requested_at, revision):
    failure = "interrupted"
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '5s'")
            pending = pending_case_deletions().filter(
                pk=case_id, deletion_requested_at=requested_at
            )
            owner_id = pending.values_list("owner_id", flat=True).first()
            if owner_id is None:
                return
            actor = (
                get_user_model()
                .objects.select_for_update()
                .filter(pk=owner_id, is_active=True)
                .first()
            )
            case = pending.select_for_update().filter(owner_id=owner_id).first()
            if case is None:
                return
            if actor is not None and has_verified_email(actor):
                if not constant_time_compare(revision, case_deletion_review(case)[1]):
                    failure = "changed"
                    return
                delete_case_record(case, case.pk, row_limit=CASE_DELETION_WORKER_ROWS)
                return
            failure = "access"
    except CaseDeletionBlocked, ProtectedError, RestrictedError:
        failure = "blocked"
    except CaseDeletionTooLarge:
        failure = "limit"
    finally:
        # The matching marker survives any rolled-back cascade. A stale
        # delivery cannot unlock or change a later request.
        if Case.objects.filter(pk=case_id, deletion_requested_at=requested_at).update(
            deletion_requested_at=None, deletion_error=failure
        ):
            transaction.on_commit(
                partial(
                    logger.warning,
                    "event=case_deletion_failed target=Case/%s error_code=%s",
                    case_id,
                    failure,
                )
            )


def collected_querysets(model, objects, using):
    """Keep lazy cascades lazy and check collected instances in bounded batches."""
    if isinstance(objects, QuerySet):
        yield objects
        return
    manager = model._base_manager.using(using)
    for ids in batched((obj.pk for obj in objects), 500, strict=False):
        yield manager.filter(pk__in=ids)


def _grouped_rows(objects, using):
    by_model = defaultdict(list)
    for obj in objects:
        by_model[type(obj)].append(obj)
    for model, group in by_model.items():
        yield from collected_querysets(model, group, using)


def _case_paths(model):
    if model._meta.label_lower in CASE_PATHS:
        return CASE_PATHS[model._meta.label_lower]
    return ("case_id",) if hasattr(model, "case_id") else ()


def _outside_written_sources(rows, lookup, value):
    return any(
        rows.filter(**{f"{field}__isnull": False})
        .exclude(**dict.fromkeys((f"{path}{lookup}" for path in paths), value))
        .exists()
        for field, paths in (
            ("text_evidence", ("text_evidence__case_id",)),
            (
                "passage",
                (
                    "passage__case_id",
                    "passage__result__case_id",
                    "passage__result__run__case_id",
                ),
            ),
        )
    )


def outside_case(rows, case_id):
    paths = _case_paths(rows.model)
    if not paths:
        return rows.exists()
    if rows.exclude(**dict.fromkeys(paths, case_id)).exists():
        return True
    label = rows.model._meta.label_lower
    if label == "text.writtenattribution":
        return _outside_written_sources(rows, "", case_id)
    if label == "phone.conversationmessagegroup":
        return (
            rows.filter(anchor__isnull=False)
            .exclude(
                anchor__case_id=case_id,
                anchor__sender_id=F("sender_id"),
                anchor__recipient_id=F("recipient_id"),
            )
            .exists()
        )
    if label == "phone.conversationmessagemembership":
        return rows.exclude(
            message__sender_id=F("group__sender_id"),
            message__recipient_id=F("group__recipient_id"),
            group__sender__case_id=case_id,
            group__recipient__case_id=case_id,
        ).exists()
    if label == "phone.messageimageattachment":
        return any(
            rows.filter(**{f"{kind}__isnull": False})
            .exclude(**{f"{kind}__case_id": case_id})
            .exists()
            for kind in ("image", "audio", "document")
        )
    if label == "socialmedia.sherlockcandidate":
        return (
            rows.filter(social_account__isnull=False)
            .exclude(social_account__person__case_id=case_id)
            .exists()
        )
    if label == "socialmedia.sherlocksiteresult":
        return (
            rows.filter(candidate__isnull=False)
            .exclude(candidate__person__case_id=case_id)
            .exists()
        )
    if label == "phone.textmessageevidence":
        from core.evidence.queries import same_case_evidence

        sourced = rows.filter(
            Q(group_source__isnull=False) | Q(voice_note__isnull=False)
        )
        return sourced.exclude(pk__in=same_case_evidence(sourced).values("pk")).exists()
    return False


def inaccessible_case_records(objects, cases, using):
    """Check which collected case records can be described to the current actor."""
    case_ids = cases.values("pk")
    for rows in _grouped_rows(objects, using):
        paths = _case_paths(rows.model)
        if (
            paths
            and rows.exclude(
                **dict.fromkeys((f"{path}__in" for path in paths), case_ids)
            ).exists()
        ):
            return True
        if (
            rows.model._meta.label_lower == "text.writtenattribution"
            and _outside_written_sources(rows, "__in", case_ids)
        ):
            return True
    return False


def cascade_conflicts(collector, case_id, *, protected=()):
    for model, objects in collector.data.items():
        for rows in collected_querysets(model, objects, collector.using):
            if outside_case(rows, case_id):
                return True
            if model._meta.label_lower == "phone.instagramstagedfile" and any(
                not case_storage_key(key, case_id)
                for key in rows.exclude(permanent_key="")
                .values_list("permanent_key", flat=True)
                .iterator()
            ):
                return True
            for field in model._meta.concrete_fields:
                if isinstance(field, FileField) and any(
                    not case_storage_key(
                        key, case_id, model_name=model._meta.model_name
                    )
                    for key in rows.exclude(**{field.name: ""})
                    .values_list(field.name, flat=True)
                    .iterator()
                ):
                    return True
    for rows in collector.fast_deletes:
        if outside_case(rows, case_id):
            return True
    for (field, _), groups in collector.field_updates.items():
        for group in groups:
            if any(
                outside_case(rows, case_id)
                for rows in collected_querysets(field.model, group, collector.using)
            ):
                return True
    return any(
        outside_case(rows, case_id)
        for rows in _grouped_rows(protected, collector.using)
    )


def retained_import_blocker(obj):
    """Include reviewed CSV links that Django's FK collector cannot see."""
    if obj._meta.label_lower == "vehicle.vehicle":
        from geo.models import VehicleLocationImport

        if VehicleLocationImport.referencing_vehicle(obj).exists():
            return "This vehicle is linked to a retained location import."
    return ""


def delete_case_record(obj, case_id, *, row_limit=None):
    """Delete under the case lock held by the authorized caller."""
    if blocker := retained_import_blocker(obj):
        raise CaseDeletionBlocked(blocker)
    using = router.db_for_write(type(obj), instance=obj)
    collector = (
        BoundedCaseDelete(using=using, origin=obj, row_limit=row_limit)
        if row_limit is not None
        else Collector(using=using, origin=obj)
    )
    collector.collect([obj])
    if cascade_conflicts(collector, case_id):
        raise CaseDeletionBlocked(CASCADE_CONFLICT)
    if not isinstance(obj, Case):
        collector.delete()
        return
    with transaction.atomic(using=using):
        from .transfer import invalidate_case_transfers

        actor_ids = list(
            obj.history_actors.using(using).values_list("user_id", flat=True)
        )
        transfer_ids = invalidate_case_transfers(case_id, using=using)
        collector.delete()
        if actor_ids:
            delete_unused_actors(actor_ids, using=using)
        if transfer_ids:
            from .transfer_tasks import clean_case_transfer

            for job_id in transfer_ids:
                clean_case_transfer.enqueue(str(job_id))
        transaction.on_commit(
            partial(logger.info, "event=case_deleted target=Case/%s", case_id),
            using=using,
        )
