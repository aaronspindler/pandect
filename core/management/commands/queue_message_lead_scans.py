"""Queue the release-time discovery of cases eligible for new message checks."""

from django.core.management.base import BaseCommand

from phone.message_lead_jobs import discover_message_lead_cases


class Command(BaseCommand):
    help = "Queue background preparation of approved message lead checks."

    def handle(self, **options):
        discover_message_lead_cases.enqueue()
        self.stdout.write("Queued discovery of approved message lead scans.")
