"""Celery transports the delivery UUID. Domain inputs stay in PostgreSQL."""

from importlib import import_module

from django.db import OperationalError, transaction
from django.utils import timezone

from config.celery import app
from core.task_delivery import (
    TASK_MODULES,
    Task,
    TaskDelivery,
    TaskExecutionError,
    TaskStatus,
    execute_delivery,
)


def _execute_task(self, delivery_id):
    try:
        execute_delivery(delivery_id)
    except OperationalError:
        if self.request.retries < self.max_retries:
            raise
        # The claim rolled back. Fail only an unclaimed delivery so a
        # concurrent successful duplicate keeps its outcome.
        TaskDelivery.objects.filter(pk=delivery_id, status=TaskStatus.READY).update(
            status=TaskStatus.FAILED, finished_at=timezone.now()
        )
        raise TaskExecutionError("Background task failed.") from None


def _register_task(name):
    return app.task(
        _execute_task,
        name=name,
        bind=True,
        shared=False,
        autoretry_for=(OperationalError,),
        retry_backoff=5,
        max_retries=8,
    )


# The publisher and worker use the same operation names and dispatch allowlist.
_delivery_tasks = {}
for _module_name in sorted(TASK_MODULES):
    for _name, _definition in vars(import_module(_module_name)).items():
        _path = f"{_module_name}.{_name}"
        if isinstance(_definition, Task) and _definition.module_path == _path:
            _delivery_tasks[_path] = _register_task(_path)

# Messages already in Redis use the original name.
execute_task = _register_task("pandect.execute")


def publish_due_tasks(*, limit=100):
    for published in range(limit):
        with transaction.atomic():
            delivery = (
                TaskDelivery.objects.ready()
                .filter(published_at__isnull=True)
                .select_for_update(skip_locked=True)
                .order_by("-priority", "enqueued_at")
                .first()
            )
            if delivery is None:
                return published
            delivery_id = str(delivery.pk)
            # Retired paths still reach the delivery handler's failure recording.
            celery_task = _delivery_tasks.get(delivery.task_path, execute_task)
            celery_task.apply_async(
                (delivery_id,),
                task_id=delivery_id,
                queue=delivery.queue_name,
                retry=False,
            )
            delivery.published_at = timezone.now()
            delivery.save(update_fields=["published_at"])
    return limit
