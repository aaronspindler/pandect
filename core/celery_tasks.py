"""Celery transports the delivery UUID. Domain inputs stay in PostgreSQL."""

from django.db import OperationalError, transaction
from django.utils import timezone

from config.celery import app
from core.task_delivery import TaskDelivery, execute_delivery


@app.task(
    name="pandect.execute",
    autoretry_for=(OperationalError,),
    retry_backoff=5,
    max_retries=8,
)
def execute_task(delivery_id):
    execute_delivery(delivery_id)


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
            execute_task.apply_async(
                (delivery_id,),
                task_id=delivery_id,
                queue=delivery.queue_name,
                retry=False,
            )
            delivery.published_at = timezone.now()
            delivery.save(update_fields=["published_at"])
    return limit
