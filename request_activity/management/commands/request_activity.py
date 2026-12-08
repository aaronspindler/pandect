"""Initialize, ingest, or check the operator request activity store."""

import os
import signal
import sqlite3
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from time import monotonic

from django.core.management.base import BaseCommand, CommandError

from request_activity.spool import (
    acknowledge,
    acknowledge_gaps,
    check_producers,
    cleanup_cursor,
    heartbeat_is_stale,
    open_pending_spool,
    parse_health_timestamp,
    pending_event_ids,
    read_batch,
    read_gap_batch,
    read_health,
    require_private_spool_directory,
    save_cleanup_position,
)
from request_activity.store import (
    StoreUnavailable,
    Writer,
    initialize_schema,
    orphan_body_ids,
    reconcile_deleted_rows,
    retry_deleted_bodies,
)

BATCH_SIZE = 250
POLL_SECONDS = 1
HEARTBEAT_SECONDS = 10
OVERDUE_BACKLOG_SECONDS = 60
RECENT_GAP_SECONDS = 300


def _heartbeat_path(spool, component):
    return spool.with_name(f"{spool.name}.{component}-health")


def _write_heartbeat(spool, component="ingest"):
    require_private_spool_directory(spool)
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", dir=spool.parent, prefix=".ingest-health-", delete=False
        ) as temp:
            temporary_path = Path(temp.name)
            temp.write(datetime.now(UTC).isoformat())
        temporary_path.replace(_heartbeat_path(spool, component))
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _read_heartbeat(spool, component):
    try:
        require_private_spool_directory(spool)
        with _heartbeat_path(spool, component).open() as marker:
            return parse_health_timestamp(marker.read(80))
    except OSError:
        return None


def _ingest_batch(spool, writer):
    batch = read_batch(str(spool), BATCH_SIZE)
    if batch:
        writer.write(batch)
        acknowledge(str(spool), [event["event_id"] for event in batch])
    gaps = read_gap_batch(str(spool), BATCH_SIZE)
    if gaps:
        writer.write_gaps(gaps)
        acknowledge_gaps(str(spool), gaps)
    return len(batch)


class Command(BaseCommand):
    help = "Manage the private OpenPandect request activity store."
    # This command must run without a connection to the case database.
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("init", "ingest", "check", "cleanup"))
        parser.add_argument(
            "--orphans",
            action="store_true",
            help="Reconcile orphaned bodies offline, with web capture stopped.",
        )
        parser.add_argument(
            "--once", action="store_true", help="Ingest at most one batch and exit."
        )

    def handle(self, *args, **options):
        action = options["action"]
        if options["once"] and action != "ingest":
            raise CommandError("--once is only available with ingest.")
        if options["orphans"] and action != "cleanup":
            raise CommandError("--orphans is only available with cleanup.")
        if action == "init":
            try:
                initialize_schema()
            except StoreUnavailable as error:
                raise CommandError(str(error)) from None
            self.stdout.write("Request activity schema is ready.")
            return

        path = os.environ.get("PANDECT_REQUEST_ACTIVITY_SPOOL", "")
        if not path:
            raise CommandError(
                "Set PANDECT_REQUEST_ACTIVITY_SPOOL to the private buffer file."
            )
        spool = Path(path)
        if action == "check":
            self._report_health(spool)
        elif action == "cleanup":
            self._cleanup(spool, orphans=options["orphans"])
        else:
            self._ingest(spool, once=options["once"])

    def _cleanup(self, spool, *, orphans):
        try:
            if orphans:
                from request_activity.bodies import delete_body, orphan_candidates

                removed = 0
                with orphan_candidates() as candidates, open_pending_spool(spool) as db:
                    reconcile_deleted_rows()
                    for ids in batched(candidates, BATCH_SIZE, strict=False):
                        queued = pending_event_ids(db, ids)
                        for event_id in orphan_body_ids(ids, queued):
                            delete_body(event_id)
                            removed += 1
                self.stdout.write(f"Cleaned {removed} orphan request bodies.")
            with cleanup_cursor(spool) as (db, after):
                count, failures, position = retry_deleted_bodies(after=after)
                save_cleanup_position(db, position)
        except OSError, sqlite3.Error, StoreUnavailable:
            raise CommandError(
                "Request activity cleanup could not be completed."
            ) from None
        self.stdout.write(f"Completed {count} pending body deletions.")
        if failures:
            raise CommandError(
                f"{failures} body deletions remain unresolved in this batch. "
                "Check the body volume and repeat cleanup to continue."
            )

    def _ingest(self, spool, *, once):
        try:
            writer = Writer()
        except StoreUnavailable as error:
            raise CommandError(str(error)) from None
        stop = Event()
        old_handler = signal.signal(signal.SIGTERM, lambda *_: stop.set())
        next_heartbeat = 0
        delay = POLL_SECONDS
        failing = False
        heartbeat_unavailable = False
        try:
            while not stop.is_set():
                try:
                    if monotonic() >= next_heartbeat:
                        writer.verify()
                        try:
                            check_producers(spool, datetime.now(UTC))
                            _write_heartbeat(spool)
                        except OSError, sqlite3.Error:
                            if not heartbeat_unavailable:
                                self.stderr.write(
                                    "Request activity ingest heartbeat unavailable."
                                )
                            heartbeat_unavailable = True
                        else:
                            heartbeat_unavailable = False
                        next_heartbeat = monotonic() + HEARTBEAT_SECONDS
                    count = _ingest_batch(spool, writer)
                except OSError, sqlite3.Error, StoreUnavailable:
                    if once:
                        raise CommandError(
                            "Ingest failed. The buffer can be replayed."
                        ) from None
                    if not failing:
                        self.stderr.write(
                            "Request activity ingest is degraded; retrying."
                        )
                        failing = True
                    stop.wait(delay)
                    delay = min(delay * 2, HEARTBEAT_SECONDS)
                    continue
                if once:
                    self.stdout.write(f"Ingested {count} buffered request records.")
                    return
                if failing:
                    self.stdout.write("Request activity ingest recovered.")
                    failing = False
                delay = POLL_SECONDS
                if not count:
                    stop.wait(POLL_SECONDS)
        finally:
            try:
                writer.close()
            finally:
                signal.signal(signal.SIGTERM, old_handler)

    def _report_health(self, spool):
        try:
            capture = read_health(spool) or {}
        except OSError, sqlite3.Error:
            capture = {}
        now = datetime.now(UTC)
        ingest_heartbeat = _read_heartbeat(spool, "ingest")
        gap = capture.get("last_gap_at")
        oldest = capture.get("queued_oldest_at")
        queued = capture.get("queued_count")
        problems = []
        for component, heartbeat in (
            ("capture", capture.get("heartbeat_at")),
            ("ingest", ingest_heartbeat),
        ):
            if heartbeat_is_stale(heartbeat, now=now):
                problems.append(f"{component} heartbeat is absent or stale")
        if gap and (now - gap).total_seconds() <= RECENT_GAP_SECONDS:
            problems.append("a capture gap occurred recently")
        if oldest and (now - oldest).total_seconds() > OVERDUE_BACKLOG_SECONDS:
            problems.append("the request buffer is overdue")
        buffered = queued if isinstance(queued, int) else "unknown"
        self.stdout.write(f"Request activity buffered records: {buffered}.")
        if problems:
            raise CommandError("; ".join(problems))
        self.stdout.write("Request activity capture and ingest are current.")
