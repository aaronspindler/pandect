"""Read a stopped collector's SQLite queue during an explicit upgrade."""

import json
import sqlite3
import stat
from contextlib import closing, contextmanager
from itertools import batched

from django.core.management.base import CommandError


@contextmanager
def _open_snapshot(path):
    try:
        directory = path.parent.stat(follow_symlinks=False).st_mode
        source = path.stat(follow_symlinks=False).st_mode
        if (
            not path.is_absolute()
            or not stat.S_ISDIR(directory)
            or not stat.S_ISREG(source)
            or (directory | source) & 0o077
        ):
            raise CommandError(
                "Use an absolute path to a private spool in a private directory."
            )
        # immutable=1 opens no journal or shared-memory files. Recover a hot
        # journal with the former collector before taking this offline copy.
        for suffix in ("-journal", "-wal"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists() and sidecar.stat().st_size:
                raise CommandError(
                    "Recover and checkpoint the stopped legacy spool before import."
                )
        with closing(
            sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("SELECT event_id, payload FROM pending_request LIMIT 0")
            yield db
    except OSError, sqlite3.Error:
        raise CommandError(
            "The legacy request spool is missing or unreadable. Restore a private copy."
        ) from None


def require_drained_spool(path):
    with _open_snapshot(path) as db:
        if db.execute("SELECT 1 FROM pending_request LIMIT 1").fetchone():
            raise CommandError(
                "The legacy spool contains request records. Stop the old collector, "
                "run import-spool --spool PATH, then remove "
                "PANDECT_REQUEST_ACTIVITY_SPOOL "
                "before orphan cleanup."
            )


def import_spool(path, writer):
    """Replay the offline snapshot through the idempotent PostgreSQL writer."""
    events = gap_count = 0
    with _open_snapshot(path) as db:
        rows = db.execute(
            "SELECT event_id, payload FROM pending_request ORDER BY sequence"
        )
        for batch in batched(rows, 32, strict=False):
            try:
                records = [json.loads(payload) for _, payload in batch]
                if any(
                    record["event_id"] != row[0]
                    for record, row in zip(records, batch, strict=True)
                ):
                    raise ValueError
                writer.write(records)
            except TypeError, ValueError, KeyError, AttributeError, RecursionError:
                raise CommandError(
                    "The legacy spool contains an invalid request record."
                ) from None
            events += len(records)

        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_gap'"
        ).fetchone():
            gaps = db.execute(
                "SELECT started_at, last_at FROM pending_gap ORDER BY started_at"
            )
        else:
            # Older collectors retained only their last observed loss.
            gaps = db.execute(
                "SELECT last_gap_at, last_gap_at FROM capture_health "
                "WHERE last_gap_at IS NOT NULL"
            )
        for batch in batched(gaps, 250, strict=False):
            writer.write_gaps(batch)
            gap_count += len(batch)
    return events, gap_count
