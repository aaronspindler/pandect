"""Run the broker publisher and Celery worker under one hosted service."""

import signal
import subprocess
import sys
from time import sleep


def main():
    stopping = False
    processes = []

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    try:
        for command in (
            [sys.executable, "manage.py", "publish_task_deliveries"],
            [
                "celery",
                "-A",
                "config.celery:app",
                "worker",
                "--queues",
                "default,analysis",
                "--concurrency",
                "1",
            ],
        ):
            if stopping:
                break
            processes.append(subprocess.Popen(command))

        while not stopping:
            for process in processes:
                if process.poll() is not None:
                    print("A hosted task process exited unexpectedly.", file=sys.stderr)
                    return 1
            sleep(0.25)
        return 0
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait()


if __name__ == "__main__":
    sys.exit(main())
