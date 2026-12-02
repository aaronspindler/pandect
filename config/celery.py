"""Celery entry point for worker processes and the outbox relay."""

import os
from logging.config import dictConfig

from celery import Celery, signals
from django.conf import settings
from kombu import Queue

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
