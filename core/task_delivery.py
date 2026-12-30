"""Record task intent with its domain transaction and claim Celery deliveries."""

import json
import logging
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from inspect import signature
from uuid import UUID

from django.db import OperationalError, transaction
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.module_loading import import_string

from core.models.task_delivery import TaskDelivery, TaskStatus

QUEUES = ("default", "analysis")
TASK_MODULES = {
    "cases.deletion",
    "cases.digests",
    "cases.transfer_tasks",
    "core.analysis.tasks",
    "core.case_search.lifecycle",
    "core.evidence.bulk_deletion",
    "core.evidence_chat.tasks",
    "core.tasks",
    "geo.tasks",
    "phone.call_history_jobs",
    "phone.conversation_deletion",
    "phone.daily_tasks",
    "phone.instagram_publication",
    "phone.message_import_files",
    "phone.message_lead_jobs",
    "socialmedia.tasks",
}
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Task:
    call: Callable
    queue_name: str
    run_after: datetime | None = None
    priority: int = 0
    atomic_dispatch: bool = False
    log_target: tuple[str, str] | None = None

    @property
    def module_path(self):
        return f"{self.call.__module__}.{self.call.__qualname__}"

    def using(self, **options):
        return replace(self, **options)

    def enqueue(self, *args, **kwargs):
        if self.queue_name not in QUEUES:
            raise ValueError("Choose a configured task queue.")
        args_kwargs = json.loads(
            json.dumps({"args": args, "kwargs": kwargs}, allow_nan=False)
        )
        delivery = TaskDelivery.objects.create(
            task_path=self.module_path,
            args_kwargs=args_kwargs,
            queue_name=self.queue_name,
            run_after=self.run_after,
            priority=self.priority,
        )

        def submit_after_commit():
            from core.celery_tasks import send_task_delivery

            send_task_delivery(delivery)

        transaction.on_commit(submit_after_commit, robust=True)
        return delivery


def task(
    function=None, *, queue_name="default", atomic_dispatch=False, log_target=None
):
    def decorate(function):
        return Task(
            function, queue_name, atomic_dispatch=atomic_dispatch, log_target=log_target
        )

    return decorate(function) if function is not None else decorate


class TaskExecutionError(Exception):
    """A task failed. Domain records retain the operation's recovery state."""


class TaskNotDue(Exception):
    def __init__(self, delay):
        self.delay = delay


def _target_reference(delivery, definition):
    if definition is None or definition.log_target is None:
        return "-"
    model, parameter = definition.log_target
    try:
        values = signature(definition.call).bind_partial(
            *delivery.args_kwargs["args"], **delivery.args_kwargs["kwargs"]
        )
        value = values.arguments.get(parameter)
        if isinstance(value, str):
            return f"{model}/{UUID(value)}"
    except TypeError, ValueError, KeyError:
        pass
    return "-"


def log_delivery(level, event, delivery, definition=None, *, detail=""):
    if not logger.isEnabledFor(level):
        return
    logger.log(
        level,
        "Task delivery event=%s delivery_id=%s task=%s queue=%s target=%s%s",
        event,
        delivery.pk,
        delivery.task_path,
        delivery.queue_name,
        _target_reference(delivery, definition),
        f" {detail}" if detail else "",
    )


def _record_failure(delivery):
    delivery.status = TaskStatus.FAILED
    delivery.finished_at = timezone.now()
    delivery.save(update_fields=["status", "finished_at"])


def _run_claimed(delivery, definition):
    eligible_at = max(delivery.enqueued_at, delivery.run_after or delivery.enqueued_at)
    queue_delay_ms = max(
        0, int((delivery.started_at - eligible_at).total_seconds() * 1000)
    )
    log_delivery(
        logging.INFO,
        "started",
        delivery,
        definition,
        detail=f"queue_delay_ms={queue_delay_ms}",
    )
    try:
        # A failed database-only dispatch rolls back its work before recording failure.
        with transaction.atomic() if definition.atomic_dispatch else nullcontext():
            value = definition.call(
                *delivery.args_kwargs["args"], **delivery.args_kwargs["kwargs"]
            )
            delivery.return_value = json.loads(json.dumps(value, allow_nan=False))
    except Exception as error:
        if definition.atomic_dispatch and isinstance(error, OperationalError):
            # Celery bounds retries for a transient database failure. A retry can
            # safely claim the same row because the dispatch transaction rolls back.
            raise
        _record_failure(delivery)
        return type(error).__name__
    delivery.status = TaskStatus.SUCCESSFUL
    delivery.finished_at = timezone.now()
    delivery.save(update_fields=["status", "finished_at", "return_value"])


def execute_delivery(delivery_id, *, retry_if_early=False):
    definition = None
    failure_type = None
    with transaction.atomic():
        delivery = (
            TaskDelivery.objects.select_for_update()
            .filter(pk=delivery_id, status=TaskStatus.READY)
            .annotate(database_now=Now())
            .first()
        )
        if delivery is None:
            logger.info("Task delivery event=not_claimed delivery_id=%s", delivery_id)
            return False
        if delivery.run_after and delivery.run_after > delivery.database_now:
            if retry_if_early:
                raise TaskNotDue(delivery.run_after - delivery.database_now)
            return False
        delivery.status = TaskStatus.RUNNING
        delivery.started_at = timezone.now()
        delivery.save(update_fields=["status", "started_at"])
        try:
            if delivery.task_path.rpartition(".")[0] not in TASK_MODULES:
                raise TypeError("Unknown task module.")
            task_definition = import_string(delivery.task_path)
            if not isinstance(task_definition, Task):
                raise TypeError("Unknown task.")
            definition = task_definition
        except Exception as error:
            _record_failure(delivery)
            failure_type = type(error).__name__
        else:
            # This keeps the claim and database work in one transaction. Losing
            # the worker before commit leaves the delivery ready for redelivery.
            if definition.atomic_dispatch:
                failure_type = _run_claimed(delivery, definition)
    if delivery.status == TaskStatus.RUNNING:
        failure_type = _run_claimed(delivery, definition)
    elapsed_ms = max(
        0, int((delivery.finished_at - delivery.started_at).total_seconds() * 1000)
    )
    if delivery.status == TaskStatus.FAILED:
        log_delivery(
            logging.WARNING,
            "failed",
            delivery,
            definition,
            detail=f"elapsed_ms={elapsed_ms} exception_type={failure_type}",
        )
        raise TaskExecutionError("Background task failed.") from None
    log_delivery(
        logging.INFO,
        "completed",
        delivery,
        definition,
        detail=f"elapsed_ms={elapsed_ms}",
    )
    return True
