"""Exercise direct PostgreSQL audit maintenance and legacy queue recovery."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from request_activity import store
from request_activity.store import StoreUnavailable

COMMAND = "request_activity.management.commands.request_activity"


def make_spool(path, count=2, *, gap_table=True):
    now = datetime.now(UTC).isoformat()
    events = [
        {
            "event_id": str(uuid4()),
            "occurred_at": now,
            "method": "GET",
            "route": "home",
            "public_html": True,
            "details": {"path": "/private/"},
        }
        for _ in range(count)
    ]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE pending_request(sequence INTEGER PRIMARY KEY, "
            "event_id TEXT, payload TEXT)"
        )
        db.executemany(
            "INSERT INTO pending_request(event_id,payload) VALUES (?,?)",
            [(e["event_id"], json.dumps(e)) for e in events],
        )
        db.execute("CREATE TABLE capture_health(last_gap_at TEXT)")
        db.execute("INSERT INTO capture_health VALUES (?)", (now,))
        if gap_table:
            db.execute("CREATE TABLE pending_gap(started_at TEXT, last_at TEXT)")
            db.execute("INSERT INTO pending_gap VALUES (?,?)", (now, now))
    path.chmod(0o600)
    return events, now


class RequestActivityCommandTests(SimpleTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.spool = self.directory / "old.sqlite"
        self.out = StringIO()

    def run_command(self, action, *args):
        call_command("request_activity", action, *args, stdout=self.out)

    def test_import_replays_all_batches_and_gaps_without_changing_source(self):
        events, now = make_spool(self.spool, 65)
        original = self.spool.read_bytes()
        with patch(f"{COMMAND}.Writer") as factory:
            writer = factory.return_value
            writer.write.side_effect = [None, StoreUnavailable("write unavailable")]
            with self.assertRaisesMessage(CommandError, "write unavailable"):
                self.run_command("import-spool", "--spool", str(self.spool))
            writer.close.assert_called_once()
            self.assertEqual(self.spool.read_bytes(), original)
            writer.reset_mock(side_effect=True)
            self.run_command("import-spool", "--spool", str(self.spool))
            self.assertEqual(
                [e for call in writer.write.call_args_list for e in call.args[0]],
                events,
            )
            writer.write_gaps.assert_called_once_with(((now, now),))
            writer.close.assert_called_once()
        self.assertEqual(self.spool.read_bytes(), original)
        self.assertEqual(list(self.directory.iterdir()), [self.spool])

    def test_old_queue_without_interval_table_imports_last_known_gap(self):
        _, now = make_spool(self.spool, 0, gap_table=False)
        with patch(f"{COMMAND}.Writer") as factory:
            self.run_command("import-spool", "--spool", str(self.spool))
            factory.return_value.write_gaps.assert_called_once_with(((now, now),))

    def test_import_requires_an_existing_consistent_source_with_matching_ids(self):
        with patch(f"{COMMAND}.Writer") as factory:
            with self.assertRaisesMessage(CommandError, "missing or unreadable"):
                self.run_command("import-spool", "--spool", str(self.spool))
            self.assertFalse(self.spool.exists())
            make_spool(self.spool, 1)
            with closing(sqlite3.connect(self.spool)) as db, db:
                db.execute("UPDATE pending_request SET event_id='mismatch'")
            with self.assertRaisesMessage(CommandError, "invalid request record"):
                self.run_command("import-spool", "--spool", str(self.spool))
            self.spool.with_name("old.sqlite-wal").write_bytes(b"test")
            with self.assertRaisesMessage(CommandError, "checkpoint"):
                self.run_command("import-spool", "--spool", str(self.spool))
            factory.return_value.write.assert_not_called()

    def test_cleanup_uses_only_postgresql_and_checks_legacy_queue_before_orphans(self):
        bodies = self.directory / "bodies"
        bodies.mkdir(mode=0o700)
        saved = bodies / f"{uuid4()}.body"
        saved.write_bytes(b"private body")
        with (
            patch.dict(
                os.environ,
                {
                    "PANDECT_REQUEST_ACTIVITY_SPOOL": str(self.spool),
                    "PANDECT_REQUEST_ACTIVITY_BODY_DIR": str(bodies),
                },
            ),
            patch(f"{COMMAND}.retry_deleted_bodies", return_value=(0, 0)) as retry,
            patch(f"{COMMAND}.reconcile_deleted_rows") as reconcile,
            patch(f"{COMMAND}.orphan_body_files", return_value=set()),
        ):
            self.run_command("cleanup")
            retry.assert_called_once_with()
            self.assertFalse(self.spool.exists())
            with self.assertRaisesMessage(CommandError, "missing or unreadable"):
                self.run_command("cleanup", "--orphans")
            make_spool(self.spool, 1)
            with self.assertRaisesMessage(CommandError, "contains request records"):
                self.run_command("cleanup", "--orphans")
            reconcile.assert_not_called()
            self.assertTrue(saved.exists())
            with patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_SPOOL": ""}):
                self.run_command("cleanup", "--orphans")
            reconcile.assert_called_once_with()
            self.assertEqual(retry.call_count, 2)
            self.assertTrue(saved.exists())

    def test_postgresql_health_reports_stalled_workers_drops_and_overdue_writes(self):
        now = datetime.now(UTC)
        with patch(f"{COMMAND}.Reader") as opened:
            reader = opened.return_value.__enter__.return_value
            reader.health.return_value = {
                "stale": True,
                "heartbeat_at": None,
                "last_gap_at": now,
                "queued_count": 1,
                "queued_oldest_at": now - timedelta(minutes=2),
            }
            with self.assertRaisesRegex(CommandError, "heartbeat.*gap.*overdue"):
                self.run_command("check")
            reader.health.return_value.update(
                stale=False, last_gap_at=None, queued_count=0, queued_oldest_at=None
            )
            self.run_command("check")
            self.assertIn("capture is current", self.out.getvalue())


class LegacyQueuePostgreSQLTests(TransactionTestCase):
    def test_reimport_keeps_committed_records_and_honors_deletion(self):
        spool = Path(self.enterContext(TemporaryDirectory()), "legacy.sqlite")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    f"PANDECT_REQUEST_ACTIVITY_{role}DSN": ""
                    for role in ("", "WRITER_", "READER_", "DELETION_", "MIGRATION_")
                },
            )
        )
        events, stamp = make_spool(spool)
        ids = [UUID(e["event_id"]) for e in events]

        # The audit schema has its own tables outside the Django test flush.
        def clear():
            with connection.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM request_activity.events WHERE event_id=ANY(%s)", (ids,)
                )
                cursor.execute(
                    "DELETE FROM request_activity.deletions WHERE event_id=ANY(%s)",
                    (ids,),
                )
                cursor.execute(
                    "DELETE FROM request_activity.capture_gaps WHERE started_at=%s",
                    (stamp,),
                )

        self.addCleanup(clear)
        args = ("request_activity", "import-spool", "--spool", str(spool))
        call_command(*args, stdout=StringIO())
        self.assertTrue(store.delete_event(ids[0]))
        call_command(*args, stdout=StringIO())
        with store.Reader() as reader:
            self.assertIsNone(reader.get(ids[0]))
            self.assertEqual(reader.get(ids[1]).details, events[1]["details"])
            self.assertIn(
                datetime.fromisoformat(stamp),
                [
                    gap.started_at
                    for gap in reader.gaps(after=datetime.fromisoformat(stamp))
                ],
            )
