"""Shared release and Compose web server settings."""

import logging

from django.conf import settings

logger = logging.getLogger("pandect.runtime")

bind = "0.0.0.0:8000"
worker_class = "asgi"
asgi_lifespan = "on"
workers = 1
timeout = 180
accesslog = "-"
logger_class = "config.privacy.PrivateAccessLogger"


def post_worker_init(worker):
    worker.log.start_request_activity()
    logger.info(
        "event=web_worker_initialized storage_backend=%s request_activity_enabled=%s",
        settings.PANDECT_MEDIA_BACKEND,
        settings.PANDECT_REQUEST_ACTIVITY_ENABLED,
    )


def worker_exit(server, worker):
    worker.log.stop_request_activity()
    logger.info("event=web_worker_stopped")
