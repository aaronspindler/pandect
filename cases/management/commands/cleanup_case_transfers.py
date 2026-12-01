from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from cases.models import CaseTransferDeletion
from cases.transfer import LIFETIME
from cases.transfer_tasks import disposable_transfers, dispose_transfer


class Command(BaseCommand):
    help = "Remove expired or finished case transfer staging after checking its ledger."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *, limit, dry_run, **options):
        if not 1 <= limit <= 1000:
            raise CommandError("Choose a limit between 1 and 1000.")
        pending = disposable_transfers().order_by("expires_at", "pk")
        fences = CaseTransferDeletion.objects.filter(
            deleted_at__lt=timezone.now() - LIFETIME
        ).order_by("deleted_at")
        if dry_run:
            self.stdout.write(
                f"{pending.count()} transfer attempts and {fences.count()} "
                "expired deletion fences eligible for cleanup."
            )
            return
        ids = list(pending.values_list("pk", flat=True)[:limit])
        completed = sum(dispose_transfer(job_id) for job_id in ids)
        deleted, _ = fences.filter(
            pk__in=list(fences.values_list("pk", flat=True)[:limit])
        ).delete()
        self.stdout.write(
            f"Cleaned {completed} attempts and {deleted} expired deletion fences."
        )
