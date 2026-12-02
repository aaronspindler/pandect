"""Celery entry point for task producers and workers."""

import logging
import os
from logging.config import dictConfig

from celery import Celery, signals
from django.conf import settings
from kombu import Queue

logger = logging.getLogger("pandect.runtime")

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("pandect", include=["core.celery_tasks"])
# Worker inspection uses Celery's native setting names to redact broker credentials.
app.config_from_object(
    {
        key.removeprefix("CELERY_").lower(): getattr(settings, key)
        for key in dir(settings)
        if key.startswith("CELERY_")
    }
)
app.conf.update(
    task_queues=(Queue("default"), Queue("analysis")),
    task_create_missing_queues=False,
)


@signals.setup_logging.connect
def configure_logging(**kwargs):
    dictConfig(settings.LOGGING)


@signals.worker_ready.connect
def log_worker_ready(sender, **kwargs):
    queues = ",".join(
        queue.name
        for queue in sender.task_consumer.queues
        if queue.name in ("default", "analysis")
    )
    logger.info(
        "event=task_worker_ready queues=%s storage_backend=%s",
        queues or "-",
        settings.PANDECT_MEDIA_BACKEND,
    )


@signals.worker_shutdown.connect
def log_worker_shutdown(**kwargs):
    logger.info("event=task_worker_stopped")
