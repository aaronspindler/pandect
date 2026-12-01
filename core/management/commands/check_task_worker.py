from datetime import timedelta
from time import monotonic, sleep
from uuid import UUID, uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.db.models import Count, Min, Q
from django.db.models.functions import Greatest
from django.utils import timezone

from core.analysis.errors import ERROR_MESSAGES
from core.analysis.tasks import process_analysis
from core.models import AnalysisRun
from core.task_delivery import QUEUES, TaskDelivery, TaskStatus
from core.tasks import worker_probe


class Command(BaseCommand):
    help = "Probe worker execution, summarize queues, or inspect one analysis run."

    def add_arguments(self, parser):
        parser.add_argument(
            "--timeout", type=int, default=30, help="Wait seconds (30)."
        )
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--queue-name", help="Queue to probe (default: default).")
        mode.add_argument(
            "--status",
            action="store_true",
            help="Summarize queue metadata without enqueuing.",
        )
        mode.add_argument(
            "--analysis-run",
            type=UUID,
            help="Show the saved run status and its 10 most recent queue deliveries.",
        )

    def handle(self, *, timeout, analysis_run, queue_name, status, **options):
        if analysis_run is not None:
            self.inspect_analysis_run(analysis_run)
            return
        if status:
            self.inspect_queues()
            return
        if timeout <= 0:
            raise CommandError("--timeout must be a positive integer.")
        if queue_name is not None:
            if queue_name not in QUEUES:
                raise CommandError(
                    "Choose a configured queue: " + ", ".join(sorted(QUEUES))
                )
            probe = worker_probe.using(queue_name=queue_name)
        else:
            probe = worker_probe

        nonce = uuid4().hex
        try:
            result = probe.enqueue(nonce)
            deadline = monotonic() + timeout
            while True:
                result.refresh_from_db()
                if result.status == TaskStatus.SUCCESSFUL:
                    if result.return_value != nonce:
                        raise CommandError(
                            f"Worker probe {result.id} returned a mismatch."
                        )
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"Worker probe {result.id}: OK ({probe.queue_name})"
                        )
                    )
                    return
                if result.status == TaskStatus.FAILED:
                    raise CommandError(
                        f"Worker probe {result.id} failed. "
                        "Inspect the private task store."
                    )
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise CommandError(
                        f"Worker probe {result.id} timed out ({result.status}). "
                        "Check the publisher, Redis connectivity, and worker logs. "
                        "The probe remains in the delivery store."
                    )
                sleep(min(0.1, remaining))
        except (DatabaseError, TaskDelivery.DoesNotExist) as error:
            raise CommandError(
                "Unable to check the worker. "
                "Check database connectivity and migrations."
            ) from error

    def inspect_queues(self):
        now = timezone.now()
        ready = Q(status=TaskStatus.READY)
        due = ready & (Q(run_after__lte=now) | Q(run_after__isnull=True))
        running = Q(status=TaskStatus.RUNNING)
        recent_failure = Q(
            status=TaskStatus.FAILED, finished_at__gte=now - timedelta(days=1)
        )
        try:
            summaries = {
                row["queue_name"]: row
                for row in TaskDelivery.objects.filter(ready | running | recent_failure)
                .order_by()
                .values("queue_name")
                .annotate(
                    ready=Count("pk", filter=due),
                    unpublished=Count("pk", filter=due & Q(published_at__isnull=True)),
                    published=Count("pk", filter=due & Q(published_at__isnull=False)),
                    scheduled=Count("pk", filter=ready & Q(run_after__gt=now)),
                    running=Count("pk", filter=running),
                    failed=Count("pk", filter=recent_failure),
                    oldest_ready=Min(Greatest("enqueued_at", "run_after"), filter=due),
                    oldest_running=Min("started_at", filter=running),
                )
            }
        except DatabaseError as error:
            raise CommandError("Unable to read queue status.") from error

        def age(timestamp):
            return (
                "—"
                if timestamp is None
                else f"{max(0, int((now - timestamp).total_seconds()))}s"
            )

        for queue in sorted(set(QUEUES) | summaries.keys()):
            counts = summaries.get(queue, {})
            self.stdout.write(
                f"{queue}: ready={counts.get('ready', 0)} "
                f"unpublished={counts.get('unpublished', 0)} "
                f"published={counts.get('published', 0)} "
                f"scheduled={counts.get('scheduled', 0)} "
                f"running={counts.get('running', 0)} "
                f"failed_24h={counts.get('failed', 0)} "
                f"oldest_ready={age(counts.get('oldest_ready'))} "
                f"oldest_running={age(counts.get('oldest_running'))}"
            )

    def inspect_analysis_run(self, run_id):
        try:
            run = AnalysisRun.objects.only("status", "error_code").get(pk=run_id)
            deliveries = list(
                TaskDelivery.objects.filter(
                    task_path=process_analysis.module_path,
                    args_kwargs={"args": [str(run.id)], "kwargs": {}},
                )
                .order_by("-enqueued_at", "-pk")
                .values(
                    "id",
                    "status",
                    "queue_name",
                    "enqueued_at",
                    "published_at",
                    "started_at",
                    "finished_at",
                )[:10]
            )
        except AnalysisRun.DoesNotExist:
            raise CommandError("Analysis run not found.") from None
        except DatabaseError as error:
            raise CommandError("Unable to read analysis and queue status.") from error

        code = run.error_code
        if code and code != "processing_failed" and code not in ERROR_MESSAGES:
            code = "unknown error"
        detail = f" ({code})" if code else ""
        self.stdout.write(f"Analysis run {run.id}: {run.status}{detail}")
        if not deliveries:
            self.stdout.write("No queue deliveries are still retained for this run.")
        for delivery in deliveries:
            self.stdout.write(
                f"Queue delivery {delivery['id']}: {delivery['status']} · "
                f"queue {delivery['queue_name']} · "
                f"queued {delivery['enqueued_at'].isoformat()} · "
                f"published {delivery['published_at'] or '—'} · "
                f"started {delivery['started_at'] or '—'} · "
                f"finished {delivery['finished_at'] or '—'}"
            )
