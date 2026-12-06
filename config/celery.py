"""Celery entry point for task producers and workers."""

import logging
import os
import re
import socket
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
    queues = {
        queue.name
        for queue in sender.task_consumer.queues
        if queue.name in ("default", "analysis")
    }
    logger.info(
        "event=task_worker_ready queues=%s storage_backend=%s",
        ",".join(sorted(queues)) or "-",
        settings.PANDECT_MEDIA_BACKEND,
    )
    revision = settings.APP_COMMIT_SHA
    if queues == {"default", "analysis"} and re.fullmatch(
        r"[0-9a-f]{40}|unknown", revision
    ):
        # Docker's default hostname is the container ID prefix. Other hostnames
        # do not identify a container in a Swarm task and cannot qualify CD.
        hostname = socket.gethostname()
        if re.fullmatch(r"[0-9a-f]{12}", hostname):
            print(
                f"PANDECT_WORKER_READY {revision} default,analysis container="
                f"{hostname}",
                flush=True,
            )


@signals.worker_shutdown.connect
def log_worker_shutdown(**kwargs):
    logger.info("event=task_worker_stopped")
