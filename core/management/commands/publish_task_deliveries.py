import logging
from time import sleep
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, close_old_connections
from kombu.exceptions import OperationalError as BrokerError
from redis.exceptions import RedisError

from core.celery_tasks import publish_due_tasks
from core.task_delivery import TaskDelivery, TaskStatus

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Publish committed task deliveries to the Celery Redis broker."

    def add_arguments(self, parser):
        parser.add_argument(
            "--republish",
            type=UUID,
            help="Send one previously published, unstarted delivery again.",
        )

    def handle(self, *, republish, **options):
        if republish is not None:
            changed = TaskDelivery.objects.filter(
                pk=republish, status=TaskStatus.READY, published_at__isnull=False
            ).update(published_at=None)
            if not changed:
                raise CommandError(
                    "No published, unstarted delivery found for that UUID."
                )
            self.stdout.write(f"Delivery {republish} is ready to publish again.")
            return
        while True:
            close_old_connections()
            try:
                published = publish_due_tasks()
            except BrokerError, RedisError, OperationalError:
                logger.warning(
                    "Unable to publish background jobs. Retrying in five seconds."
                )
                sleep(5)
            else:
                if not published:
                    sleep(1)
