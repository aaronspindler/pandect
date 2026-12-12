from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from phone.instagram_imports import interrupted_publications
from phone.instagram_publication import expire_review
from phone.models import InstagramReview


class Command(BaseCommand):
    help = "Recover missed Instagram review expiry without interrupting publication."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=25)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *, limit, dry_run, **options):
        if not 1 <= limit <= 100:
            raise CommandError("Choose a limit between 1 and 100.")
        overdue = (
            InstagramReview.objects.filter(
                Q(state__in=(InstagramReview.State.DRAFT, InstagramReview.State.FAILED))
                | interrupted_publications(),
                expires_at__lte=timezone.now(),
            )
            .order_by("expires_at", "pk")
            .values_list("case_id", "pk")
        )
        if dry_run:
            self.stdout.write(f"{overdue.count()} overdue Instagram reviews.")
            return
        # Recheck each review under its case lock and commit cleanup separately.
        for case_id, review_id in overdue[:limit]:
            expire_review.call(case_id, review_id)
        self.stdout.write(f"{overdue.count()} overdue Instagram reviews remaining.")
