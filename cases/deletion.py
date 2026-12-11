"""Check the scope of an ORM deletion before exposing or applying its cascade."""

import logging
from collections import defaultdict
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from itertools import batched

from django.contrib.auth import get_user_model
from django.db import connection, router, transaction
from django.db.models import F, FileField, Q, QuerySet
from django.db.models.deletion import Collector, ProtectedError, RestrictedError
from django.utils import timezone

from accounts.verification import has_verified_email
from core.storage import case_storage_key
from core.task_delivery import task
from core.usage_budget import CapacityLock, lock_capacity, reserve

from .models import Case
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
    return rows.only(*fields, *extra_fields)


class BoundedCaseDelete(BoundedCaseCollector, Collector):
    def related_objects(self, related_model, related_fields, objs):
        rows = super().related_objects(related_model, related_fields, objs)
        return deletion_records(rows)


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
def queue_case_deletion(case):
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
    finish_case_deletion.enqueue(str(case.pk), case.deletion_requested_at.isoformat())


@task(queue_name="analysis", log_target=("Case", "case_id"))
def finish_case_deletion(case_id, requested_at):
    with maintenance_worker_slot() as acquired:
        if acquired:
            _finish_case_deletion(case_id, requested_at)
        elif (
            pending_case_deletions()
            .filter(pk=case_id, deletion_requested_at=requested_at)
            .exists()
        ):
            finish_case_deletion.using(
                run_after=timezone.now() + timedelta(minutes=2)
            ).enqueue(case_id, requested_at)


def _finish_case_deletion(case_id, requested_at):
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


def delete_case_record(obj, case_id, *, row_limit=None):
    """Delete under the case lock held by the authorized caller."""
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
