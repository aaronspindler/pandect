"""Exercise replay, filtering, and summaries with synthetic request activity."""

import os
import sqlite3
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import psycopg
from django.core.management.base import CommandError
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from request_activity import store
from request_activity.management.commands.request_activity import (
    Command,
    _ingest_batch,
    _read_heartbeat,
    _write_heartbeat,
)
from request_activity.spool import (
    acknowledge,
    encode_event,
    open_writer,
    read_batch,
    read_gap_batch,
    read_health,
    write_batch,
)
from request_activity.store import (
    Reader,
    StoreUnavailable,
    Writer,
    delete_event,
    initialize_schema,
    normalize_fingerprint,
    normalize_ip,
    reconcile_deleted_rows,
    retry_deleted_bodies,
)

TEST_DSN = os.environ.get("PANDECT_REQUEST_ACTIVITY_TEST_DSN", "")


class RequestStoreTests(TestCase):
    def test_exact_values_are_canonical(self):
        self.assertEqual(normalize_ip(" 2001:0db8:0::123 "), "2001:db8::123")
        self.assertEqual(normalize_ip("::ffff:192.0.2.1"), "192.0.2.1")
        self.assertEqual(normalize_fingerprint(f"V2:{'A' * 64}"), f"v2:{'a' * 64}")
        for value in ("2001:db8::1%en0", "192.0.2.1/24", "192.0.2.1, 192.0.2.2"):
            with self.assertRaises(ValueError):
                normalize_ip(value)
        with self.assertRaises(ValueError):
            normalize_fingerprint("v1:ab")

    @patch.dict(
        os.environ,
        {"PANDECT_REQUEST_ACTIVITY_READER_DSN": "dbname=example user=reader"},
    )
    def test_reader_cannot_use_the_application_database(self):
        with (
            patch.dict(os.environ, {"POSTGRES_DB": "example"}),
            self.assertRaises(StoreUnavailable),
        ):
            with Reader():
                self.fail("Reject the Pandect database before connecting.")

    @patch(
        "request_activity.management.commands.request_activity.read_gap_batch",
        return_value=[],
    )
    @patch("request_activity.management.commands.request_activity.acknowledge")
    @patch("request_activity.management.commands.request_activity.read_batch")
    def test_ingest_acknowledges_only_after_commit(
        self, read_batch, acknowledge, read_gaps
    ):
        spool = Path("synthetic-buffer.sqlite3")
        event = {"event_id": str(uuid4())}
        read_batch.return_value = [event]
        writer = Mock()
        writer.write.side_effect = StoreUnavailable
        with self.assertRaises(StoreUnavailable):
            _ingest_batch(spool, writer)
        acknowledge.assert_not_called()

        writer.write.side_effect = lambda batch: acknowledge.assert_not_called()
        self.assertEqual(_ingest_batch(spool, writer), 1)
        acknowledge.assert_called_once_with(str(spool), [event["event_id"]])

    def test_spool_access_requires_a_private_directory(self):
        with TemporaryDirectory() as temporary_dir:
            directory = Path(temporary_dir)
            spool = directory / "spool.sqlite3"
            event = {"event_id": str(uuid4())}
            now = datetime.now(UTC)
            with open_writer(spool) as buffered:
                write_batch(buffered, [encode_event(event)], now.isoformat(), None)

            self.assertEqual(spool.stat().st_mode & 0o777, 0o600)
            directory.chmod(0o755)
            with self.assertRaises(PermissionError):
                read_batch(spool, limit=10)
            with self.assertRaises(PermissionError):
                read_health(spool)
            with self.assertRaises(PermissionError):
                acknowledge(spool, [event["event_id"]])

            directory.chmod(0o700)
            self.assertEqual(read_batch(spool, limit=10), [event])
            self.assertEqual(read_health(spool)["heartbeat_at"], now)
            acknowledge(spool, [event["event_id"]])
            self.assertEqual(read_batch(spool, limit=10), [])

    def test_ingest_heartbeat_requires_a_private_directory(self):
        with TemporaryDirectory() as temporary_dir:
            directory = Path(temporary_dir)
            spool = directory / "spool.sqlite3"
            _write_heartbeat(spool)
            heartbeat = _read_heartbeat(spool, "ingest")
            self.assertIsNotNone(heartbeat)

            directory.chmod(0o755)
            with self.assertRaises(PermissionError):
                _write_heartbeat(spool)
            self.assertIsNone(_read_heartbeat(spool, "ingest"))

            directory.chmod(0o700)
            self.assertEqual(_read_heartbeat(spool, "ingest"), heartbeat)

    def test_health_tracks_capture_and_ingest_without_expiring_history(self):
        with TemporaryDirectory() as temporary_dir:
            spool = Path(temporary_dir) / "spool.sqlite3"
            now = datetime.now(UTC)
            with open_writer(spool) as buffered:
                write_batch(buffered, [], now.isoformat(), None)

            output = StringIO()
            command = Command(stdout=output)
            with self.assertRaisesRegex(CommandError, "ingest heartbeat"):
                command._report_health(spool)

            _write_heartbeat(spool)
            command._report_health(spool)
            self.assertIn("buffered records: 0", output.getvalue())

            with open_writer(spool) as buffered:
                gap = now - timedelta(seconds=1)
                write_batch(buffered, [], now.isoformat(), gap.isoformat())
            with self.assertRaisesRegex(CommandError, "capture gap occurred recently"):
                command._report_health(spool)

    @patch("request_activity.management.commands.request_activity.Writer")
    @patch("request_activity.management.commands.request_activity._ingest_batch")
    @patch(
        "request_activity.management.commands.request_activity._write_heartbeat",
        side_effect=OSError,
    )
    def test_heartbeat_write_failure_does_not_block_ingest(
        self, heartbeat, ingest, writer
    ):
        spool = Path(self.enterContext(TemporaryDirectory())) / "queue.sqlite"
        ingest.return_value = 1
        output = StringIO()
        command = Command(stdout=output, stderr=StringIO())
        command._ingest(spool, once=True)
        heartbeat.assert_called_once_with(spool)
        ingest.assert_called_once_with(spool, writer.return_value)
        self.assertIn("Ingested 1 buffered request records", output.getvalue())
        with patch(
            "request_activity.management.commands.request_activity.check_producers",
            side_effect=sqlite3.OperationalError("database or disk is full"),
        ):
            command._ingest(spool, once=True)
        self.assertEqual(ingest.call_count, 2)


@skipUnless(
    TEST_DSN,
    "Requires a dedicated disposable request activity PostgreSQL test database.",
)
class RequestStorePostgreSQLTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        database = conninfo_to_dict(TEST_DSN).get("dbname", "")
        if not database.startswith(("test_", "synthetic-")):
            raise AssertionError(
                "Use an explicitly named disposable request activity test database."
            )
        with psycopg.connect(TEST_DSN) as connection:
            if (
                connection.execute(
                    "SELECT to_regnamespace('request_activity')"
                ).fetchone()[0]
                is not None
            ):
                raise AssertionError("The disposable telemetry schema must be empty.")
        cls.enterClassContext(
            patch.dict(
                os.environ,
                {
                    "PANDECT_REQUEST_ACTIVITY_MIGRATION_DSN": TEST_DSN,
                    "PANDECT_REQUEST_ACTIVITY_WRITER_DSN": TEST_DSN,
                    "PANDECT_REQUEST_ACTIVITY_READER_DSN": TEST_DSN,
                    "PANDECT_REQUEST_ACTIVITY_DELETION_DSN": TEST_DSN,
                },
            )
        )
        cls.addClassCleanup(cls.drop_schema)
        initialize_schema()
        initialize_schema()

    @classmethod
    def drop_schema(cls):
        with psycopg.connect(TEST_DSN) as connection:
            connection.execute("DROP SCHEMA IF EXISTS request_activity CASCADE")

    def setUp(self):
        with psycopg.connect(TEST_DSN) as connection:
            connection.execute(
                """TRUNCATE request_activity.events, request_activity.deletions,
                            request_activity.capture_gaps"""
            )

    @staticmethod
    def event(when, fingerprint=None, *, public_html=True, ip="2001:db8::1"):
        return {
            "event_id": str(uuid4()),
            "occurred_at": when.isoformat(),
            "method": "GET",
            "status": 200,
            "route": "home" if public_html else "cases",
            "ip": ip,
            "fingerprint": fingerprint,
            "public_html": public_html,
        }

    def test_replay_keyset_pagination_and_exact_versioned_lookup(self):
        first = datetime(2026, 1, 1, 23, 50, tzinfo=UTC)
        second = datetime(2026, 1, 2, 0, 1, tzinfo=UTC)
        original = f"v1:{'a' * 64}"
        second_version = f"v2:{'a' * 64}"

        batch = [
            self.event(first, original),
            self.event(first, original),
            self.event(second, original),
            self.event(second, second_version),
            self.event(second),
            self.event(first, second_version, public_html=False),
        ]
        writer = Writer()
        self.addCleanup(writer.close)
        writer.verify()
        with TemporaryDirectory() as temporary_dir:
            spool = Path(temporary_dir) / "spool.sqlite3"
            with open_writer(spool) as buffered:
                write_batch(
                    buffered, map(encode_event, batch), second.isoformat(), None
                )
            writer.write(batch)
            self.assertEqual(_ingest_batch(spool, writer), len(batch))
            self.assertEqual(read_batch(spool, limit=10), [])

        with Reader() as reader:
            first_page = reader.lookup(fingerprint=original, limit=2)
            second_page = reader.lookup(
                fingerprint=original, cursor=first_page.next_cursor, limit=2
            )
            self.assertEqual(
                [row.occurred_at for row in first_page.rows], [second, first]
            )
            self.assertEqual(first_page.first_seen, first)
            self.assertEqual(first_page.last_seen, second)
            self.assertEqual(len(second_page.rows), 1)
            self.assertIsNone(second_page.next_cursor)
            self.assertNotIn(
                second_page.rows[0].event_id, [row.event_id for row in first_page.rows]
            )
            self.assertEqual(
                len(reader.lookup(ip="2001:0db8::1", before=second).rows), 3
            )

    def test_old_and_new_records_search_account_and_preserve_wire_values(self):
        writer = Writer()
        self.addCleanup(writer.close)
        when = datetime.now(UTC) - timedelta(days=800)
        legacy = self.event(when)
        account = uuid4()
        detail = {
            "path": "/sample",
            "headers": [["x-test", "first"], ["x-test", "\x00second"]],
        }
        enriched = self.event(when) | {"account_id": str(account), "details": detail}
        writer.write([legacy, enriched])
        with Reader() as reader:
            old = reader.get(legacy["event_id"])
            self.assertEqual(old.details, {})
            self.assertIsNone(old.account_id)
            self.assertEqual(reader.get(enriched["event_id"]).details, detail)
            page = reader.lookup(account_id=account)
            self.assertEqual([r.account_id for r in page.rows], [account])
            self.assertEqual(page.rows[0].details, {"path": "/sample"})
            self.assertIsNone(reader.get(uuid4()))

    def test_million_and_first_request_is_searchable_alongside_old_records(self):
        now = datetime.now(UTC)
        old_account = uuid4()
        old = self.event(now - timedelta(days=800)) | {"account_id": old_account}
        newest_account = uuid4()
        newest = self.event(now) | {"account_id": newest_account}
        writer = Writer()
        self.addCleanup(writer.close)
        writer.write([old])
        with psycopg.connect(TEST_DSN) as db:
            db.execute("""
                INSERT INTO request_activity.events
                    (event_id, occurred_at, method, route, public_html)
                SELECT lpad(to_hex(n), 32, '0')::uuid, now(), 'GET', 'other', false
                FROM generate_series(1, 999999) AS n
                """)
        writer.write([newest])
        with Reader() as reader:
            self.assertEqual(
                reader.lookup(account_id=old_account).rows[0].event_id,
                UUID(old["event_id"]),
            )
            self.assertEqual(
                reader.lookup(account_id=newest_account).rows[0].event_id,
                UUID(newest["event_id"]),
            )

    def test_legacy_schema_upgrade_preserves_rows_and_removes_capacity(self):
        legacy = self.event(datetime.now(UTC) - timedelta(days=800))
        writer = Writer()
        self.addCleanup(writer.close)
        writer.write([legacy])
        for version in (1, 2):
            with self.subTest(version=version):
                with psycopg.connect(TEST_DSN) as connection:
                    connection.execute("""
                        ALTER TABLE request_activity.events DROP COLUMN account_id,
                            DROP COLUMN path_preview, DROP COLUMN details,
                            DROP COLUMN body_stored
                        """)
                    connection.execute(
                        "DROP TABLE request_activity.deletions, "
                        "request_activity.capture_gaps"
                    )
                    if version == 2:
                        connection.execute(
                            "CREATE TABLE request_activity.capacity (n bigint)"
                        )
                        connection.execute("""
                            CREATE FUNCTION request_activity.bound_retained_events()
                            RETURNS trigger LANGUAGE plpgsql
                            AS 'BEGIN RETURN NULL; END;'
                            """)
                        for operation in ("insert", "delete"):
                            connection.execute(
                                sql.SQL("""
                                CREATE TRIGGER {} AFTER {} ON request_activity.events
                                FOR EACH STATEMENT EXECUTE PROCEDURE
                                    request_activity.bound_retained_events()
                                """).format(
                                    sql.Identifier(f"count_retained_{operation}s"),
                                    sql.SQL(operation),
                                )
                            )
                    connection.execute(
                        "UPDATE request_activity.schema_revision SET version=%s",
                        (version,),
                    )
                initialize_schema()
                initialize_schema()
                writer.verify()
                with Reader() as reader:
                    self.assertEqual(reader.get(legacy["event_id"]).details, {})
                with psycopg.connect(TEST_DSN) as connection:
                    self.assertIsNone(
                        connection.execute(
                            "SELECT to_regclass('request_activity.capacity')"
                        ).fetchone()[0]
                    )

    def test_deleted_event_cannot_be_restored_by_replay(self):
        writer = Writer()
        self.addCleanup(writer.close)
        when = datetime.now(UTC)
        event = self.event(when) | {
            "details": {"body": {"state": "complete", "captured_bytes": 5}}
        }
        event_id = UUID(event["event_id"])
        with TemporaryDirectory() as directory:
            buffer = Path(directory) / "pending.sqlite"
            with open_writer(buffer) as db:
                write_batch(db, [encode_event(event)], when.isoformat(), None)
            writer.write([event])
            with patch(
                "request_activity.store._cleanup_deleted_body", side_effect=OSError
            ):
                self.assertTrue(delete_event(event_id))
            self.assertFalse(delete_event(event_id))
            self.assertEqual(_ingest_batch(buffer, writer), 1)
            with Reader() as reader:
                self.assertIsNone(reader.get(event_id))
            # A fresh maintenance process has no producer-pinned directory FD.
            # An empty replacement mount cannot prove this known body was erased.
            with patch.dict(
                os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": directory}
            ):
                self.assertEqual(retry_deleted_bodies(), (0, 1, None))
                receipt = Path(directory) / f"{event_id}.deleting"
                self.assertFalse(receipt.exists())
                saved = Path(directory) / f"{event_id}.body"
                saved.write_bytes(b"12345")
                from request_activity.bodies import erasing_retained_body

                with self.assertRaisesRegex(OSError, "interrupted"):
                    with erasing_retained_body(event_id):
                        raise OSError("interrupted before ledger commit")
                with patch(
                    "request_activity.bodies.erasing_retained_body", side_effect=OSError
                ):
                    with self.assertRaises(CommandError):
                        Command(stdout=StringIO())._cleanup(buffer, orphans=True)
                self.assertFalse(saved.exists())
                self.assertEqual(receipt.read_bytes(), b"")
                self.assertEqual(retry_deleted_bodies(), (1, 0, None))
                self.assertFalse(receipt.exists())
                self.assertEqual(retry_deleted_bodies(), (0, 0, None))

        # After restoring an older data snapshot, restoring the current deletion
        # ledger and reconciling while offline removes the old record again.
        with psycopg.connect(TEST_DSN) as connection:
            connection.execute(
                """INSERT INTO request_activity.events
                (event_id, occurred_at, method, route, public_html)
                VALUES (%s, now(), 'GET', 'other', false)""",
                (event_id,),
            )
        reconcile_deleted_rows()
        with Reader() as reader:
            self.assertIsNone(reader.get(event_id))

    def test_offline_cleanup_keeps_buffered_and_stored_bodies_and_honors_deletions(
        self,
    ):
        writer = Writer()
        self.addCleanup(writer.close)
        now = datetime.now(UTC)
        body = {"body": {"state": "complete", "captured_bytes": 4}}
        stored, queued, erased, abandoned = [
            self.event(now) | {"details": body} for _ in range(4)
        ]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bodies = root / "bodies"
            bodies.mkdir(mode=0o700)
            spool = root / "spool.sqlite"
            with patch.dict(
                os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": str(bodies)}
            ):
                with open_writer(spool) as db:
                    write_batch(
                        db, map(encode_event, [queued, erased]), now.isoformat(), None
                    )
                writer.write([stored, erased])
                (bodies / f"{erased['event_id']}.body").write_bytes(b"test")
                self.assertTrue(delete_event(erased["event_id"]))
                # A restore can reintroduce the erased body and a stale pending row.
                # The durable deletion fence wins even before that spool row is acked.
                for event in (stored, queued, erased, abandoned):
                    (bodies / f"{event['event_id']}.body").write_bytes(b"test")
                (bodies / f"{erased['event_id']}.deleting").touch(mode=0o600)
                Command(stdout=StringIO())._cleanup(spool, orphans=True)
                self.assertEqual(
                    {f.stem for f in bodies.iterdir()},
                    {stored["event_id"], queued["event_id"]},
                )
                self.assertEqual(_ingest_batch(spool, writer), 2)
                with Reader() as reader:
                    self.assertIsNone(reader.get(erased["event_id"]))
                    self.assertIsNotNone(reader.get(queued["event_id"]))

    def test_cleanup_skips_locked_body_and_retries_after_its_release(self):
        busy, available = uuid4(), uuid4()
        with psycopg.connect(TEST_DSN) as connection:
            connection.execute(
                """INSERT INTO request_activity.deletions (event_id, body_pending)
                   VALUES (%s, true), (%s, true)""",
                (busy, available),
            )
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": directory}),
        ):
            blocked = Path(directory, f"{busy}.body")
            ready = Path(directory, f"{available}.body")
            blocked.touch(mode=0o600)
            ready.touch(mode=0o600)
            with psycopg.connect(TEST_DSN) as concurrent:
                concurrent.execute(
                    """SELECT event_id FROM request_activity.deletions
                       WHERE event_id = %s FOR UPDATE""",
                    (busy,),
                )
                self.assertEqual(retry_deleted_bodies(), (1, 1, None))
                self.assertTrue(blocked.exists())
                self.assertFalse(ready.exists())
            self.assertEqual(retry_deleted_bodies(), (1, 0, None))
            self.assertFalse(blocked.exists())

    def test_ordinary_cleanup_cannot_replace_a_missing_spool_for_orphan_reconciliation(
        self,
    ):
        now = datetime.now(UTC)
        queued = self.event(now) | {
            "details": {"body": {"state": "complete", "captured_bytes": 4}}
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bodies = root / "bodies"
            bodies.mkdir(mode=0o700)
            spool = root / "requests.sqlite"
            with open_writer(spool) as db:
                write_batch(db, [encode_event(queued)], now.isoformat(), None)
            with patch.dict(
                os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": str(bodies)}
            ):
                saved = bodies / f"{queued['event_id']}.body"
                saved.write_bytes(b"test")
                offline = spool.rename(root / "offline.sqlite")
                command = Command(stdout=StringIO())
                command._cleanup(spool, orphans=False)
                self.assertFalse(spool.exists())
                cursor = root / "requests.sqlite.cleanup-position"
                self.assertEqual(cursor.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(CommandError):
                    command._cleanup(spool, orphans=True)
                self.assertFalse(spool.exists())
                self.assertEqual(saved.read_bytes(), b"test")
                offline.rename(spool)
                command._cleanup(spool, orphans=True)
                self.assertEqual(saved.read_bytes(), b"test")
                self.assertEqual(read_batch(spool, 10), [queued])

    def test_cleanup_rotates_past_missing_bodies_and_reports_incomplete_batches(self):
        ids = [uuid4() for _ in range(252)]
        start = datetime.now(UTC)
        with psycopg.connect(TEST_DSN) as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO request_activity.deletions
                       (event_id, deleted_at, body_pending) VALUES (%s, %s, true)""",
                    [
                        (event_id, start + timedelta(seconds=i))
                        for i, event_id in enumerate(ids)
                    ],
                )
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": directory}),
        ):
            root = Path(directory)
            spool = root / "queue.sqlite"
            first, last = root / f"{ids[1]}.body", root / f"{ids[-1]}.body"
            first.touch(mode=0o600)
            last.touch(mode=0o600)
            command = Command(stdout=StringIO())
            with self.assertRaisesRegex(CommandError, "249 body deletions remain"):
                command._cleanup(spool, orphans=False)
            self.assertFalse(first.exists())
            self.assertTrue(last.exists())
            with self.assertRaisesRegex(CommandError, "1 body deletions remain"):
                command._cleanup(spool, orphans=False)
            self.assertFalse(last.exists())
            self.assertFalse(spool.exists())
            self.assertEqual(
                command.stdout._out.getvalue().count(
                    "Completed 1 pending body deletions."
                ),
                2,
            )

    def test_disjoint_gap_intervals_survive_replay_and_restart(self):
        writer = Writer()
        self.addCleanup(writer.close)
        first = datetime.now(UTC) - timedelta(minutes=20)
        later = first + timedelta(minutes=10)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "pending.sqlite"
            for start in (first, later):
                end = start + timedelta(seconds=3)
                gap = (start.isoformat(), end.isoformat())
                with open_writer(path) as db:
                    write_batch(db, [], end.isoformat(), end.isoformat(), gaps=[gap])
                writer.write_gaps([gap])
                _ingest_batch(path, writer)
        with Reader() as reader:
            self.assertEqual([g.started_at for g in reader.gaps()], [later, first])
            self.assertEqual([g.started_at for g in reader.gaps(after=later)], [later])

    def test_older_spooled_clock_rollback_is_ingested_and_acknowledged(self):
        writer = Writer()
        self.addCleanup(writer.close)
        now = datetime.now(UTC)
        later = now + timedelta(seconds=30)
        gap = later.isoformat(), now.isoformat()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "pending.sqlite"
            with open_writer(path) as db:
                write_batch(db, [], gap[1], gap[1], gaps=[gap])
            _ingest_batch(path, writer)
            self.assertEqual(read_gap_batch(path, 10), [])
        with Reader() as reader:
            [record] = reader.gaps()
        self.assertEqual((record.started_at, record.last_at), (now, later))

    def test_runtime_database_roles_can_only_use_their_own_operations(self):
        names = {
            role: sql.Identifier(f"audit_test_{uuid4().hex}")
            for role in ("WRITER", "READER", "DELETION")
        }
        with psycopg.connect(TEST_DSN, autocommit=True) as db:
            can_create_role = db.execute(
                """SELECT rolsuper OR rolcreaterole FROM pg_roles
                   WHERE rolname=current_user"""
            ).fetchone()[0]
            if not can_create_role:
                self.skipTest("Requires a disposable cluster role with CREATEROLE.")
            privileges = {
                "WRITER": (
                    "INSERT ON request_activity.events",
                    "SELECT(event_id) ON request_activity.deletions",
                    "INSERT, UPDATE(last_at), SELECT(started_at,last_at) "
                    "ON request_activity.capture_gaps",
                ),
                "READER": (
                    "SELECT ON request_activity.events, request_activity.capture_gaps",
                ),
                "DELETION": (
                    "DELETE, SELECT(event_id,body_stored) ON request_activity.events",
                    "INSERT, SELECT, UPDATE(body_pending) "
                    "ON request_activity.deletions",
                ),
            }
            try:
                for role, name in names.items():
                    db.execute(sql.SQL("CREATE ROLE {}").format(name))
                    db.execute(sql.SQL("GRANT {} TO CURRENT_USER").format(name))
                    db.execute(
                        sql.SQL("GRANT USAGE ON SCHEMA request_activity TO {}").format(
                            name
                        )
                    )
                    for privilege in privileges[role]:
                        db.execute(
                            sql.SQL("GRANT {} TO {}").format(sql.SQL(privilege), name)
                        )
                original_connect = store._connect

                def connect_as(role):
                    conn = original_connect(role)
                    conn.execute(sql.SQL("SET ROLE {}").format(names[role]))
                    return conn

                with patch("request_activity.store._connect", side_effect=connect_as):
                    writer = Writer()
                    self.addCleanup(writer.close)
                    writer.verify()
                    event = self.event(datetime.now(UTC))
                    writer.write([event])
                    gap = [(event["occurred_at"], event["occurred_at"])]
                    writer.write_gaps(gap)
                    with Reader() as reader:
                        self.assertIsNotNone(reader.get(event["event_id"]))
                        self.assertEqual(len(reader.gaps()), 1)
                        with self.assertRaises(psycopg.Error):
                            reader.connection.execute(
                                "DELETE FROM request_activity.events"
                            )
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                        writer.connection.execute(
                            "SELECT details FROM request_activity.events"
                        )
                    self.assertTrue(delete_event(event["event_id"]))
                    writer.write([event])
                    with Reader() as reader:
                        self.assertIsNone(reader.get(event["event_id"]))
            finally:
                for name in names.values():
                    if db.execute(
                        "SELECT to_regrole(%s)", (name.as_string(db),)
                    ).fetchone()[0]:
                        db.execute(sql.SQL("DROP OWNED BY {}").format(name))
                        db.execute(sql.SQL("DROP ROLE {}").format(name))
