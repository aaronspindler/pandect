"""Display operational task metadata in the local Flower dashboard."""

enable_events = False
read_only = True
persistent = False
max_tasks = 1000
tasks_columns = "name,uuid,state,received,started,runtime,worker,retries"


def format_task(task):
    task.args = task.kwargs = task.result = ""
    task.exception = task.traceback = None
    return task
