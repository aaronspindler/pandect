from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from core.task_delivery import QUEUES, TaskDelivery, TaskStatus


class Command(BaseCommand):
    help = "Prune old finished Celery delivery records."

    def add_arguments(self, parser):
        parser.add_argument("--queue-name", choices=QUEUES)
        parser.add_argument("--min-age-days", type=int, default=14)
        parser.add_argument("--failed-min-age-days", type=int, default=30)
        parser.add_argument("--dry-run", action="store_true")

    def handle(
        self, *, queue_name, min_age_days, failed_min_age_days, dry_run, **options
    ):
        if min(min_age_days, failed_min_age_days) < 1:
            raise CommandError("Retention ages must be at least one day.")
        now = timezone.now()
        finished = TaskDelivery.objects.filter(
            Q(
                status=TaskStatus.SUCCESSFUL,
                finished_at__lte=now - timedelta(days=min_age_days),
            )
            | Q(
                status=TaskStatus.FAILED,
                finished_at__lte=now - timedelta(days=failed_min_age_days),
            )
        )
        if queue_name is not None:
            finished = finished.filter(queue_name=queue_name)
        if dry_run:
            self.stdout.write(f"Eligible finished deliveries: {finished.count()}")
            return
        deleted, _ = finished.delete()
        self.stdout.write(f"Pruned finished deliveries: {deleted}")
