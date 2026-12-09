"""Maintain PostgreSQL request history and import an older collector's queue."""

import os
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from request_activity.store import (
    Reader,
    StoreUnavailable,
    Writer,
    initialize_schema,
    orphan_body_files,
    reconcile_deleted_rows,
    retry_deleted_bodies,
)

BATCH_SIZE = 250


class Command(BaseCommand):
    help = "Manage Pandect's request audit history."
    # A separate audit database can be maintained independently of the case database.
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "action", choices=("init", "check", "cleanup", "import-spool")
        )
        parser.add_argument(
            "--orphans",
            action="store_true",
            help="Reconcile orphaned bodies offline, with web capture stopped.",
        )
        parser.add_argument(
            "--spool",
            type=Path,
            help="Private copy of a stopped legacy collector's SQLite spool.",
        )

    def handle(self, *args, **options):
        action = options["action"]
        if options["orphans"] and action != "cleanup":
            raise CommandError("--orphans is only available with cleanup.")
        if bool(options["spool"]) != (action == "import-spool"):
            raise CommandError(
                "Use import-spool --spool PATH to import a legacy spool."
            )
        try:
            if action == "init":
                initialize_schema()
                self.stdout.write("Request activity schema is ready.")
            elif action == "check":
                self._report_health()
            elif action == "cleanup":
                self._cleanup(orphans=options["orphans"])
            else:
                from request_activity.legacy_spool import import_spool

                with closing(Writer()) as writer:
                    events, gaps = import_spool(options["spool"], writer)
                self.stdout.write(
                    f"Replayed {events} request records and {gaps} gap intervals."
                )
        except StoreUnavailable as error:
            raise CommandError(str(error)) from None
        except OSError:
            raise CommandError("Request activity storage is unavailable.") from None

    def _cleanup(self, *, orphans):
        if orphans:
            from request_activity.bodies import (
                clean_orphan_files,
                offline_body_directory,
            )

            with offline_body_directory() as directory:
                legacy = os.environ.get("PANDECT_REQUEST_ACTIVITY_SPOOL")
                if legacy:
                    from request_activity.legacy_spool import require_drained_spool

                    require_drained_spool(Path(legacy))
                reconcile_deleted_rows()
                removed = clean_orphan_files(directory, orphan_body_files, BATCH_SIZE)
            self.stdout.write(f"Cleaned {removed} orphan request body files.")

        count, failures = retry_deleted_bodies()
        self.stdout.write(f"Completed {count} pending body deletions.")
        if failures:
            raise CommandError(
                f"{failures} body deletions remain unresolved in this batch. "
                "Check the body volume and repeat cleanup to continue."
            )

    def _report_health(self):
        with Reader() as reader:
            health = reader.health()
        now = datetime.now(UTC)
        self.stdout.write(
            f"Buffered records reported by web workers: {health['queued_count']}."
        )
        problems = []
        if health["stale"]:
            problems.append("capture heartbeat is absent or stale")
        if health["last_gap_at"] and now - health["last_gap_at"] <= timedelta(
            minutes=5
        ):
            problems.append("a capture gap occurred recently")
        if health["queued_oldest_at"] and now - health["queued_oldest_at"] > timedelta(
            seconds=60
        ):
            problems.append("the request buffer is overdue")
        if problems:
            raise CommandError(". ".join(problems))
        self.stdout.write("Request activity capture is current.")
