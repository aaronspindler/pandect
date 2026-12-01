#!/bin/sh
set -eu

python - <<'PY'
import os
import sys

from redis import Redis
from redis.exceptions import RedisError

try:
    with Redis.from_url(
        os.environ["PANDECT_CELERY_BROKER_URL"],
        socket_connect_timeout=3,
        socket_timeout=3,
    ) as broker:
        broker.ping()
except (KeyError, ValueError, RedisError, OSError):
    sys.exit("The private Redis broker is unavailable or misconfigured.")
PY

python manage.py migrate --noinput
printf 'PANDECT_WORKER_PREPARED %s\n' "$APP_COMMIT_SHA"
# Compose smoke uses a separate publisher service and exercises one queue here.
if [ "$#" -eq 1 ]; then
    exec celery -A config.celery:app worker --queues "$1" --concurrency 1
fi
exec python /app/scripts/run-hosted-task-worker.py
