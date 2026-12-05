"""Exercise replay, filtering, and summaries with synthetic request activity."""

import os
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from django.core.management.base import CommandError
from psycopg.conninfo import conninfo_to_dict

from request_activity.management.commands.request_activity import (
    Command,
    _ingest_batch,
    _read_heartbeat,
    _write_heartbeat,
)
from request_activity.spool import (
    acknowledge,
    open_writer,
    read_batch,
    read_health,
    write_batch,
)
from request_activity.store import (
    Reader,
    StoreUnavailable,
    VersionCounts,
    Writer,
    initialize_schema,
    normalize_fingerprint,
    normalize_ip,
    prune_expired,
)

TEST_DSN = os.environ.get("PANDECT_REQUEST_ACTIVITY_TEST_DSN", "")
TEST_ROW_CAP = 12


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

    @patch("request_activity.management.commands.request_activity.acknowledge")
    @patch("request_activity.management.commands.request_activity.read_batch")
    def test_ingest_acknowledges_only_after_commit(self, read_batch, acknowledge):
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
                write_batch(buffered, [event], now.isoformat(), None)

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

    def test_health_tracks_capture_ingest_and_retention_without_traffic(self):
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
            with self.assertRaisesRegex(CommandError, "retention is absent"):
                command._report_health(spool)
            _write_heartbeat(spool, "retention")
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
        spool = Path("synthetic-buffer.sqlite3")
        ingest.return_value = 1
        output = StringIO()
        command = Command(stdout=output, stderr=StringIO())
        command._ingest(spool, once=True)
        heartbeat.assert_called_once_with(spool)
        ingest.assert_called_once_with(spool, writer.return_value)
        self.assertIn("Ingested 1 buffered request records", output.getvalue())

    @patch(
        "request_activity.management.commands.request_activity.prune_expired",
        return_value=(5, True),
    )
    def test_incomplete_retention_does_not_mark_maintenance_current(self, prune):
        with TemporaryDirectory() as temporary_dir:
            spool = Path(temporary_dir) / "spool.sqlite3"
            with self.assertRaisesRegex(CommandError, "Expired .* records remain"):
                Command(stdout=StringIO())._prune(spool)
            self.assertIsNone(_read_heartbeat(spool, "retention"))
            prune.return_value = (1, False)
            Command(stdout=StringIO())._prune(spool)
            self.assertIsNotNone(_read_heartbeat(spool, "retention"))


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
                    "PANDECT_REQUEST_ACTIVITY_RETENTION_DSN": TEST_DSN,
                },
            )
        )
        cls.addClassCleanup(cls.drop_schema)
        with patch("request_activity.store.MAX_RETAINED_EVENTS", TEST_ROW_CAP):
            initialize_schema()
            initialize_schema()

    @classmethod
    def drop_schema(cls):
        with psycopg.connect(TEST_DSN) as connection:
            connection.execute("DROP SCHEMA IF EXISTS request_activity CASCADE")

    def setUp(self):
        with psycopg.connect(TEST_DSN) as connection:
            connection.execute("DELETE FROM request_activity.events")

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

    def test_replay_lookup_keyset_and_repeat_versions(self):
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
                write_batch(buffered, batch, second.isoformat(), None)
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
            report = reader.repeat_summary(end_date=date(2026, 1, 2))

        self.assertEqual(report.end_date - report.start_date, timedelta(days=29))
        self.assertEqual(report.eligible_requests, 5)
        self.assertEqual(report.unknown_fingerprints, 1)
        self.assertEqual(
            report.versions, (VersionCounts("v1", 1, 1), VersionCounts("v2", 1, 0))
        )
        self.assertEqual(report.latest_record_at, second)

    def test_ingest_charges_capacity_once_per_batch(self):
        writer = Writer()
        self.addCleanup(writer.close)
        writer.verify()
        now = datetime.now(UTC)
        events = [self.event(now) for _ in range(4)]
        with writer.connection.transaction():
            writer.write(events[:1])
            count_updates = (
                "SELECT n_tup_upd FROM pg_stat_xact_user_tables "
                "WHERE relid = 'request_activity.capacity'::regclass"
            )
            before = writer.connection.execute(count_updates).fetchone()["n_tup_upd"]
            writer.write(events)
            after = writer.connection.execute(count_updates).fetchone()["n_tup_upd"]
            self.assertEqual(after - before, 1)

    def test_existing_schema_upgrade_bounds_ingestion_even_without_retention(self):
        # The disposable schema can represent a version one store with history.
        with psycopg.connect(TEST_DSN) as connection:
            connection.execute("""
                DROP FUNCTION request_activity.bound_retained_events() CASCADE
                """)
            connection.execute("DROP TABLE request_activity.capacity")
            connection.execute("UPDATE request_activity.schema_revision SET version=1")
        source = "192.0.2.53"
        now = datetime.now(UTC)
        writer = Writer()
        self.addCleanup(writer.close)
        with self.assertRaisesRegex(
            StoreUnavailable, "Initialize the bounded request activity schema"
        ):
            writer.verify()
        accepted = [self.event(now, ip=source) for _ in range(TEST_ROW_CAP - 1)]
        accepted.append(self.event(now - timedelta(days=100), ip=source))
        writer.write(accepted)
        writer.close()
        with patch("request_activity.store.MAX_RETAINED_EVENTS", TEST_ROW_CAP):
            initialize_schema()
        writer.verify()
        writer.write(accepted)  # Retrying already accepted records costs no capacity.
        extra = self.event(now, ip=source)
        with self.assertRaises(StoreUnavailable):
            writer.write([extra])
        with Reader() as reader:
            self.assertEqual(len(reader.lookup(ip=source).rows), TEST_ROW_CAP)

        self.assertEqual(prune_expired(90), (1, False))
        writer.write([extra])
        with Reader() as reader:
            rows = reader.lookup(ip=source).rows
        self.assertEqual(len(rows), TEST_ROW_CAP)
        self.assertTrue(all(row.occurred_at == now for row in rows))

    def test_retention_prunes_old_events_without_deleting_recent_records(self):
        now = datetime.now(UTC)
        source = "192.0.2.53"
        writer = Writer()
        self.addCleanup(writer.close)
        writer.write(
            [
                self.event(when, ip=source)
                for when in (now - timedelta(days=95), now - timedelta(days=1))
            ]
        )
        removed, pending = prune_expired(90)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(pending)
        with Reader() as reader:
            rows = reader.lookup(ip=source).rows
        self.assertEqual([row.occurred_at for row in rows], [now - timedelta(days=1)])
