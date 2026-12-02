"""Display operational task metadata in the local Flower dashboard."""

import os

from celery import current_app
from flower.views.monitor import Metrics
from tornado.web import HTTPError

password = os.environ.get("PANDECT_FLOWER_PASSWORD")
if not password:
    raise RuntimeError("Set PANDECT_FLOWER_PASSWORD before starting Flower.")
basic_auth = [f"pandect:{password}"]
enable_events = False
read_only = True
persistent = False
max_tasks = 1000
tasks_columns = "name,uuid,state,received,started,runtime,worker,retries"

# Flower consumes events and inspection replies without acknowledgments.
# Leave recovery of Redis task reservations to the workers.
current_app.conf.broker_transport_options = {"ack_emulation": False}


async def _metrics_disabled(self):
    raise HTTPError(404)


Metrics.get = _metrics_disabled


def format_task(task):
    task.args = task.kwargs = task.result = ""
    task.exception = task.traceback = None
    return task
