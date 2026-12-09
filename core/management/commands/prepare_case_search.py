from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from cases.models import Case
from core.case_search.cloudflare import HostedSearchError, configured_destination
from core.case_search.indexing import prepare_case_search, search_index_status
from core.case_search.lifecycle import enqueue
from core.case_search.r2 import configured_source
from core.models import HostedSearchIndex


class Command(BaseCommand):
    help = "Reconcile configured Cloudflare indexes or retry retired instance cleanup."

    def add_arguments(self, parser):
        parser.add_argument("--case", dest="case_id", type=UUID)
        parser.add_argument("--status", action="store_true")
        parser.add_argument("--retry", action="store_true")
        parser.add_argument("--confirm-interrupted", type=UUID, metavar="TOKEN")
        parser.add_argument("--cleanup", action="store_true")
        parser.add_argument("--use-r2", action="store_true")

    def handle(
        self, *, case_id, status, retry, confirm_interrupted, cleanup, use_r2, **options
    ):
        if use_r2:
            if not case_id or status or retry or confirm_interrupted or cleanup:
                raise CommandError("Use --use-r2 with a single --case.")
            destination = configured_destination()
            try:
                if not destination or not configured_source(destination["account"]):
                    raise CommandError("Configure the private R2 search source first.")
            except HostedSearchError as exc:
                raise CommandError(
                    "The R2 search configuration is incomplete."
                ) from exc
        if cleanup:
            if settings.PANDECT_AIRGAP:
                raise CommandError("The installation is in air-gap mode.")
            with transaction.atomic():
                retired = HostedSearchIndex.objects.select_for_update().filter(
                    ~Exists(
                        Case.objects.filter(pk=OuterRef("case_key")).filter(
                            Q(external_ai_enabled=False)
                            | Q(deletion_requested_at__isnull=False)
                        )
                    ),
                    retired=True,
                )
                if case_id:
                    retired = retired.filter(case_key=case_id)
                count = 0
                for index in retired:
                    index.failures = 0
                    enqueue(index)
                    count += 1
            self.stdout.write(f"Queued {count} private instance cleanup deliveries.")
            return
        if (status or confirm_interrupted) and not case_id:
            raise CommandError("Select a case with --case.")
        cases = Case.objects.filter(external_ai_enabled=True).select_related("owner")
        if case_id:
            cases = cases.filter(pk=case_id)
        if status:
            for receipt in HostedSearchIndex.objects.filter(
                case_key=case_id, retired=True
            ):
                self.stdout.write(
                    f"Private instance cleanup {receipt.status}. {receipt.error_code}"
                )
            for case in cases:
                state = search_index_status(case)
                self.stdout.write(
                    f"{state['label']} Complete passages: {state['passages']}. "
                    f"Delivery: {state['token']}"
                )
            return
        count = sum(
            prepare_case_search(
                case,
                case.owner,
                retry=retry,
                interrupted_token=confirm_interrupted,
                use_r2=use_r2,
            )
            for case in cases.iterator()
        )
        self.stdout.write(f"Queued {count} private search indexes.")
