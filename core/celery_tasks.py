"""Celery transports the delivery UUID. Domain inputs stay in PostgreSQL."""

import logging
from datetime import timedelta
from importlib import import_module
from math import ceil
from uuid import UUID

from celery.exceptions import Ignore
from django.db import DatabaseError, OperationalError
from django.utils import timezone
from kombu.exceptions import OperationalError as BrokerError
from redis.exceptions import RedisError

from config.celery import app
from core.task_delivery import (
    TASK_MODULES,
    Task,
    TaskDelivery,
    TaskExecutionError,
    TaskNotDue,
    TaskStatus,
    execute_delivery,
    log_delivery,
)

logger = logging.getLogger("core.task_delivery.transport")
MAX_BROKER_DELAY = timedelta(days=1)


def _execute_task(self, delivery_id):
    try:
        delivery_id = str(UUID(delivery_id))
    except AttributeError, TypeError, ValueError:
        logger.warning("Task delivery event=invalid_id")
        raise TaskExecutionError("Invalid task delivery ID.") from None
    try:
        execute_delivery(delivery_id, retry_if_early=True)
    except TaskNotDue as error:
        # Wake within the Redis reservation window and let PostgreSQL decide
        # when to start. Deferral does not consume an execution retry.
        delay = ceil(min(error.delay, MAX_BROKER_DELAY).total_seconds())
        try:
            self.signature_from_request(countdown=delay).apply_async()
        except (BrokerError, RedisError) as error:
            logger.error(
                "Task delivery event=defer_failed delivery_id=%s exception_type=%s",
                delivery_id,
                type(error).__name__,
            )
            raise TaskExecutionError(
                "Unable to defer scheduled delivery. Resend the unstarted delivery."
            ) from None
        logger.info(
            "Task delivery event=deferred delivery_id=%s delay_seconds=%s",
            delivery_id,
            delay,
        )
        raise Ignore() from None
    except OperationalError:
        if self.request.retries < self.max_retries:
            logger.warning(
                "Task delivery event=retrying delivery_id=%s reason=database "
                "retry=%s max_retries=%s",
                delivery_id,
                self.request.retries + 1,
                self.max_retries,
            )
            # Celery renders the exception message when reporting retries.
            raise OperationalError("Database temporarily unavailable.") from None
        # The claim rolled back. Fail only an unclaimed delivery so a
        # concurrent successful duplicate keeps its outcome.
        try:
            recorded = TaskDelivery.objects.filter(
                pk=delivery_id, status=TaskStatus.READY
            ).update(status=TaskStatus.FAILED, finished_at=timezone.now())
        except DatabaseError:
            recorded = "unavailable"
        logger.error(
            "Task delivery event=retries_exhausted delivery_id=%s reason=database "
            "failure_recorded=%s",
            delivery_id,
            recorded,
        )
        raise TaskExecutionError("Background task failed.") from None
    except TaskExecutionError:
        raise
    except Exception as error:
        logger.error(
            "Task delivery event=execution_error delivery_id=%s exception_type=%s",
            delivery_id,
            type(error).__name__,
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


# Producers and workers use the same operation names and dispatch allowlist.
_delivery_tasks = {}
for _module_name in sorted(TASK_MODULES):
    for _name, _definition in vars(import_module(_module_name)).items():
        _path = f"{_module_name}.{_name}"
        if isinstance(_definition, Task) and _definition.module_path == _path:
            _delivery_tasks[_path] = (_definition, _register_task(_path))

# Messages already in Redis use the original name.
execute_task = _register_task("pandect.execute")


def send_task_delivery(delivery):
    delivery_id = str(delivery.pk)
    # Retired paths still reach the delivery handler's failure recording.
    definition, celery_task = _delivery_tasks.get(
        delivery.task_path, (None, execute_task)
    )
    now = timezone.now()
    eta = None
    if delivery.run_after and delivery.run_after > now:
        eta = min(delivery.run_after, now + MAX_BROKER_DELAY)
    try:
        app.send_task(
            celery_task.name,
            args=(delivery_id,),
            task_id=delivery_id,
            queue=delivery.queue_name,
            eta=eta,
            # The Redis transport treats 0 as its highest priority.
            priority=max(0, min(9, 9 - delivery.priority)),
        )
    except (BrokerError, RedisError) as error:
        log_delivery(
            logging.ERROR,
            "publish_failed",
            delivery,
            definition,
            detail=f"exception_type={type(error).__name__}",
        )
        return False
    try:
        TaskDelivery.objects.filter(pk=delivery.pk).update(published_at=timezone.now())
    except DatabaseError:
        log_delivery(logging.WARNING, "publish_timestamp_failed", delivery, definition)
    scheduled_for = delivery.run_after.isoformat() if delivery.run_after else "-"
    log_delivery(
        logging.INFO,
        "published",
        delivery,
        definition,
        detail=f"scheduled_for={scheduled_for}",
    )
    return True
