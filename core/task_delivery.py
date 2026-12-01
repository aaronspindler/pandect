"""Record task intent with its domain transaction and claim Celery deliveries."""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from django.db import transaction
from django.utils import timezone
from django.utils.module_loading import import_string

from core.models.task_delivery import TaskDelivery, TaskStatus

QUEUES = ("default", "analysis")
TASK_MODULES = {
    "cases.transfer_tasks",
    "core.analysis.tasks",
    "core.case_search.lifecycle",
    "core.evidence_chat.tasks",
    "core.tasks",
    "geo.tasks",
    "phone.call_history_jobs",
    "phone.daily_tasks",
    "phone.message_import_files",
}
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Task:
    call: Callable
    queue_name: str
    run_after: datetime | None = None
    priority: int = 0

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
        return TaskDelivery.objects.create(
            task_path=self.module_path,
            args_kwargs=args_kwargs,
            queue_name=self.queue_name,
            run_after=self.run_after,
            priority=self.priority,
        )


def task(function=None, *, queue_name="default"):
    def decorate(function):
        return Task(function, queue_name)

    return decorate(function) if function is not None else decorate


class TaskExecutionError(Exception):
    """A task failed. Domain records retain the operation's recovery state."""


def execute_delivery(delivery_id):
    with transaction.atomic():
        delivery = (
            TaskDelivery.objects.ready()
            .select_for_update()
            .filter(pk=delivery_id)
            .first()
        )
        if delivery is None:
            return False
        delivery.status = TaskStatus.RUNNING
        delivery.started_at = timezone.now()
        delivery.save(update_fields=["status", "started_at"])

    try:
        if delivery.task_path.rpartition(".")[0] not in TASK_MODULES:
            raise TypeError("Unknown task module.")
        definition = import_string(delivery.task_path)
        if not isinstance(definition, Task):
            raise TypeError("Unknown task.")
        value = definition.call(
            *delivery.args_kwargs["args"], **delivery.args_kwargs["kwargs"]
        )
        delivery.return_value = json.loads(json.dumps(value, allow_nan=False))
    except Exception as error:
        delivery.status = TaskStatus.FAILED
        delivery.finished_at = timezone.now()
        delivery.save(update_fields=["status", "finished_at"])
        logger.warning(
            "Task %s (%s) failed (%s).",
            delivery.pk,
            delivery.task_path,
            type(error).__name__,
        )
        raise TaskExecutionError("Background task failed.") from None

    delivery.status = TaskStatus.SUCCESSFUL
    delivery.finished_at = timezone.now()
    delivery.save(update_fields=["status", "finished_at", "return_value"])
    return True
