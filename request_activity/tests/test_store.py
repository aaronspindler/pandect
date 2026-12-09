"""Exercise replay, filtering, and summaries with synthetic request activity."""

import os
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import override_settings
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from request_activity import store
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

    def test_database_selection_defaults_to_django_and_honors_an_explicit_location(
        self,
    ):
        with patch.dict(os.environ, {}, clear=True):
            db = connections["default"].settings_dict
            for role in ("READER", "WRITER", "MIGRATION", "DELETION"):
                self.assertEqual(
                    conninfo_to_dict(store._connection_info(role))["dbname"], db["NAME"]
                )
            os.environ["PANDECT_REQUEST_ACTIVITY_READER_DSN"] = (
                "dbname=archive user=reader"
            )
            with self.assertRaises(StoreUnavailable):
                store._connection_info("WRITER")
            os.environ["PANDECT_REQUEST_ACTIVITY_DSN"] = "dbname=archive user=auditor"
            self.assertEqual(
                conninfo_to_dict(store._connection_info("WRITER"))["dbname"], "archive"
            )
            self.assertEqual(
                conninfo_to_dict(store._connection_info("READER"))["user"], "reader"
            )
            os.environ["PANDECT_REQUEST_ACTIVITY_WRITER_DSN"] = (
                "dbname=other user=writer"
            )
            with self.assertRaises(StoreUnavailable):
                store._connection_info("WRITER")

    def test_roles_must_select_the_same_server_for_an_audit_database(self):
        common = "postgresql://auditor@audit.internal/archive"
        with patch.dict(
            os.environ, {"PANDECT_REQUEST_ACTIVITY_DSN": common}, clear=True
        ):
            for different in (
                "host=elsewhere.internal",
                "hostaddr=192.0.2.3",
                "port=15432",
                "service=archive",
                "load_balance_hosts=random",
            ):
                with self.subTest(different=different):
                    os.environ["PANDECT_REQUEST_ACTIVITY_DELETION_DSN"] = (
                        f"dbname=archive user=deleter host=audit.internal {different}"
                    )
                    with self.assertRaises(StoreUnavailable):
                        store._connection_info("DELETION")

            # Env-supplied host and an explicit default port resolve identically.
            os.environ["PGHOST"] = "audit.internal"
            deleter = "dbname=archive user=deleter port=5432"
            os.environ["PANDECT_REQUEST_ACTIVITY_DELETION_DSN"] = deleter
            self.assertEqual(store._connection_info("DELETION"), deleter)
            # A service may define a different host and port for omitted settings.
            os.environ["PGSERVICE"] = "audit"
            with self.assertRaises(StoreUnavailable):
                store._connection_info("DELETION")

    def test_tcp_liveness_defaults_and_explicit_tuning(self):
        for extra, idle in (("", "10"), (" keepalives_idle=7", "7")):
            with (
                self.subTest(extra=extra),
                patch.dict(
                    os.environ,
                    {"PANDECT_REQUEST_ACTIVITY_DSN": f"user=audit dbname=audit{extra}"},
                    clear=True,
                ),
                patch("request_activity.store.psycopg.connect") as connect,
            ):
                store._connect("WRITER")
                params = connect.call_args.kwargs
                self.assertEqual(params["keepalives"], "1")
                self.assertEqual(params["keepalives_idle"], idle)
                self.assertEqual(params["keepalives_interval"], "5")
                self.assertEqual(params["keepalives_count"], "3")
                self.assertEqual(params["tcp_user_timeout"], "25000")

    def test_maintenance_requires_writable_primary_and_history_uses_primary(self):
        with (
            patch.dict(
                os.environ,
                {
                    "PANDECT_REQUEST_ACTIVITY_DSN": "user=a dbname=a",
                    "PANDECT_REQUEST_ACTIVITY_READER_DSN": (
                        "user=reader dbname=a target_session_attrs=standby"
                    ),
                    "PANDECT_REQUEST_ACTIVITY_WRITER_DSN": (
                        "user=writer dbname=a target_session_attrs=read-write"
                    ),
                },
                clear=True,
            ),
            patch("request_activity.store.psycopg.connect") as connect,
        ):
            for role in ("DELETION", "WRITER", "MIGRATION", "READER"):
                with self.subTest(role=role):
                    store._connect(role)
                    self.assertEqual(
                        connect.call_args.kwargs["target_session_attrs"],
                        "primary" if role == "READER" else "read-write",
                    )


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
                            request_activity.capture_gaps, request_activity.producers"""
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
        writer.write(batch)
        writer.close()
        writer.write(batch)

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

    def test_writer_reconnects_and_finishes_pending_request_after_session_loss(self):
        writer = Writer()
        self.addCleanup(writer.close)
        event = self.event(datetime.now(UTC))
        writer.begin([event])
        with psycopg.connect(TEST_DSN) as db:
            stopped = db.execute(
                "SELECT pg_terminate_backend(%s, 2000)",
                (writer.connection.info.backend_pid,),
            ).fetchone()[0]
            self.assertTrue(stopped)
        with self.assertRaises(StoreUnavailable):
            writer.write([event])
        writer.write([event])
        writer.write([event])
        with Reader() as reader:
            self.assertEqual(len(reader.lookup().rows), 1)
            self.assertEqual(reader.get(event["event_id"]).status, 200)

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
        for version in (1, 2, 3):
            with self.subTest(version=version):
                with psycopg.connect(TEST_DSN) as connection:
                    connection.execute("DROP INDEX request_activity.capture_gaps_last")
                    connection.execute("DROP INDEX request_activity.deletions_pending")
                    connection.execute(
                        "CREATE INDEX deletions_pending ON request_activity.deletions "
                        "(deleted_at, event_id) WHERE body_pending"
                    )
                    connection.execute(
                        "DROP TRIGGER finalize_capture ON request_activity.events"
                    )
                    connection.execute(
                        "DROP FUNCTION request_activity.require_pending_capture()"
                    )
                    connection.execute(
                        "DROP TABLE request_activity.producers, "
                        "request_activity.cleanup_position"
                    )
                    connection.execute(
                        "ALTER TABLE request_activity.events DROP COLUMN "
                        "capture_pending"
                    )
                    connection.execute(
                        "ALTER TABLE request_activity.deletions DROP COLUMN "
                        "capture_pending"
                    )
                    if version < 3:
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
            writer.write([event])
            with patch(
                "request_activity.store._cleanup_deleted_body", side_effect=OSError
            ):
                self.assertTrue(delete_event(event_id))
            self.assertFalse(delete_event(event_id))
            writer.begin([event])
            writer.write([event])
            with Reader() as reader:
                self.assertIsNone(reader.get(event_id))
            # A fresh maintenance process has no producer-pinned directory FD.
            # An empty replacement mount cannot prove this known body was erased.
            with patch.dict(
                os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": directory}
            ):
                self.assertEqual(retry_deleted_bodies(), (0, 1))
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
                        call_command(
                            "request_activity",
                            "cleanup",
                            "--orphans",
                            stdout=StringIO(),
                        )
                self.assertFalse(saved.exists())
                self.assertEqual(receipt.read_bytes(), b"")
                self.assertEqual(retry_deleted_bodies(), (1, 0))
                self.assertFalse(receipt.exists())
                self.assertEqual(retry_deleted_bodies(), (0, 0))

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

    def test_offline_cleanup_keeps_started_and_stored_bodies_and_honors_deletions(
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
            with patch.dict(
                os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": str(bodies)}
            ):
                writer.begin([queued, erased])
                writer.write([stored, erased])
                (bodies / f"{erased['event_id']}.body").write_bytes(b"test")
                self.assertTrue(delete_event(erased["event_id"]))
                # A restore can reintroduce the erased body and a stale pending row.
                # The durable deletion fence wins over a later completion.
                for event in (stored, queued, erased, abandoned):
                    (bodies / f"{event['event_id']}.body").write_bytes(b"test")
                    (bodies / f"{event['event_id']}.part").write_bytes(b"staging")
                (bodies / f"{erased['event_id']}.deleting").touch(mode=0o600)
                call_command(
                    "request_activity", "cleanup", "--orphans", stdout=StringIO()
                )
                self.assertEqual(
                    {f.name for f in bodies.iterdir()},
                    {f"{stored['event_id']}.body", f"{queued['event_id']}.body"},
                )
                writer.write([queued, erased])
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
                self.assertEqual(retry_deleted_bodies(), (1, 1))
                self.assertTrue(blocked.exists())
                self.assertFalse(ready.exists())
            self.assertEqual(retry_deleted_bodies(), (1, 0))
            self.assertFalse(blocked.exists())

    def test_offline_cleanup_restores_bodyless_history_without_masking_missing_bytes(
        self,
    ):
        writer = Writer()
        self.addCleanup(writer.close)
        restored = self.event(datetime.now(UTC))
        writer.write([restored])
        # The restored event predates an operator deletion from a later ledger.
        with psycopg.connect(TEST_DSN) as db:
            db.execute(
                """INSERT INTO request_activity.deletions (event_id, body_pending)
                   VALUES (%s, false)""",
                (restored["event_id"],),
            )

        def cleanup():
            call_command("request_activity", "cleanup", "--orphans", stdout=StringIO())

        with TemporaryDirectory() as root, override_settings(BASE_DIR=Path(root)):
            custom = Path(root, "private-mount")
            with patch.dict(
                os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": str(custom)}
            ):
                with self.assertRaises(CommandError):
                    cleanup()
                self.assertFalse(custom.exists())

            default = Path(root, "data", "request-bodies")

            def assert_missing_volume():
                with self.assertRaisesRegex(
                    CommandError, "Restore the request body volume"
                ):
                    cleanup()
                self.assertFalse(default.exists())

            with patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": ""}):
                cleanup()
                self.assertEqual(default.stat().st_mode & 0o777, 0o700)
                with Reader() as reader:
                    self.assertIsNone(reader.get(restored["event_id"]))

                default.rmdir()
                event = self.event(datetime.now(UTC))
                writer.begin([event])
                assert_missing_volume()
                event["details"] = {"body": {"state": "complete", "captured_bytes": 4}}
                writer.write([event])
                assert_missing_volume()
                self.assertTrue(delete_event(event["event_id"]))
                assert_missing_volume()

    def test_operator_deletion_during_capture_disposes_of_the_late_body_once(self):
        writer = Writer()
        self.addCleanup(writer.close)
        event = self.event(datetime.now(UTC))
        event_id = UUID(event["event_id"])
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": directory}),
        ):
            writer.begin([event])
            self.assertTrue(delete_event(event_id))
            body = Path(directory, f"{event_id}.body")
            body.write_bytes(b"test")
            event["details"] = {"body": {"state": "complete", "captured_bytes": 4}}
            writer.write([event])
            self.assertEqual(retry_deleted_bodies(), (1, 0))
            self.assertFalse(body.exists())
            writer.write([event])
            self.assertEqual(retry_deleted_bodies(), (0, 0))
            with Reader() as reader:
                self.assertIsNone(reader.get(event_id))

    def test_pending_deletion_retries_abandoned_staged_or_published_bodies(self):
        writer = Writer()
        self.addCleanup(writer.close)
        for suffix in (".part", ".body"):
            with self.subTest(suffix=suffix), TemporaryDirectory() as root:
                original, replacement = (
                    Path(root, "original"),
                    Path(root, "replacement"),
                )
                original.mkdir(mode=0o700)
                replacement.mkdir(mode=0o700)
                event = self.event(datetime.now(UTC))
                writer.begin([event])
                writer.close()
                private_file = original / (event["event_id"] + suffix)
                private_file.write_bytes(b"synthetic")
                with patch.dict(
                    os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": str(replacement)}
                ):
                    self.assertTrue(delete_event(event["event_id"]))
                    self.assertEqual(retry_deleted_bodies(), (0, 1))
                self.assertTrue(private_file.exists())
                with patch.dict(
                    os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": str(original)}
                ):
                    # Offline scanning must leave this file as proof for the
                    # deletion ledger, including when only staging survived.
                    call_command(
                        "request_activity", "cleanup", "--orphans", stdout=StringIO()
                    )
                    self.assertFalse(private_file.exists())
                    self.assertEqual(retry_deleted_bodies(), (0, 0))

    def test_reused_postgres_pid_cannot_conceal_a_dead_producer(self):
        writer = Writer()
        self.addCleanup(writer.close)
        now = datetime.now(UTC)
        recent = now - timedelta(seconds=1)
        with psycopg.connect(TEST_DSN, autocommit=True) as bystander:
            bystander.execute(
                """INSERT INTO request_activity.producers
                   (id, backend_pid, heartbeat_at, queued_count)
                   VALUES (%s, pg_backend_pid(), %s, 0)""",
                (uuid4(), recent),
            )
            with Reader() as reader:
                self.assertTrue(reader.health()["stale"])
                writer.heartbeat(uuid4(), now)
                self.assertFalse(reader.health()["stale"])
                self.assertEqual([gap.started_at for gap in reader.gaps()], [recent])

    def test_closed_and_stalled_workers_report_coverage_gaps_independently(self):
        now = datetime.now(UTC)
        previous = now - timedelta(seconds=5)
        stalled = Writer()
        healthy = Writer()
        self.addCleanup(stalled.close)
        self.addCleanup(healthy.close)
        stalled_id, healthy_id = uuid4(), uuid4()
        stalled.heartbeat(stalled_id, previous, 2, previous)
        stalled.close()
        healthy.heartbeat(healthy_id, now, 1, now)
        with Reader() as reader:
            self.assertEqual([gap.started_at for gap in reader.gaps()], [previous])
            state = reader.health()
            self.assertFalse(state["stale"])
            self.assertEqual(state["queued_count"], 1)
            self.assertEqual(state["queued_oldest_at"], now)
            old = now - 2 * store.HEARTBEAT_GRACE
            stalled.heartbeat(stalled_id, old)
            healthy.heartbeat(healthy_id, now)
            self.assertTrue(reader.health()["stale"])
            self.assertIn(old, [g.started_at for g in reader.gaps()])
            stalled.retire(stalled_id)
            self.assertFalse(reader.health()["stale"])
            healthy.retire(healthy_id)
            self.assertTrue(reader.health()["stale"])

    def test_interrupted_request_is_durable_and_its_finalization_is_idempotent(self):
        event = self.event(datetime.now(UTC)) | {
            "status": None,
            "details": {"path": "/search/", "outcome": "pending"},
        }
        writer = Writer()
        self.addCleanup(writer.close)
        writer.begin([event])
        writer.close()
        with Reader() as reader:
            self.assertEqual(
                reader.get(event["event_id"]).details["outcome"], "pending"
            )
            self.assertEqual(reader.lookup().rows[0].details["outcome"], "pending")
            final = event | {
                "status": 200,
                "account_id": uuid4(),
                "details": {"outcome": "complete"},
            }
            writer.write([final])
            writer.begin([event])
            writer.write([final | {"status": 499}])
            row = reader.get(event["event_id"])
            self.assertEqual(
                (row.status, row.account_id, row.details),
                (200, final["account_id"], final["details"]),
            )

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
            first, last = root / f"{ids[1]}.body", root / f"{ids[-1]}.body"
            first.touch(mode=0o600)
            last.touch(mode=0o600)
            output = StringIO()
            with self.assertRaisesRegex(CommandError, "249 body deletions remain"):
                call_command("request_activity", "cleanup", stdout=output)
            self.assertFalse(first.exists())
            self.assertTrue(last.exists())
            with self.assertRaisesRegex(CommandError, "1 body deletions remain"):
                call_command("request_activity", "cleanup", stdout=output)
            self.assertFalse(last.exists())
            self.assertEqual(
                output.getvalue().count("Completed 1 pending body deletions."),
                2,
            )

    def test_disjoint_gap_intervals_survive_replay_and_restart(self):
        writer = Writer()
        self.addCleanup(writer.close)
        first = datetime.now(UTC) - timedelta(minutes=20)
        later = first + timedelta(minutes=10)
        for start in (first, later):
            gap = (start, start + timedelta(seconds=3))
            writer.write_gaps([gap])
            writer.close()
            writer.write_gaps([gap])
        with Reader() as reader:
            self.assertEqual([g.started_at for g in reader.gaps()], [later, first])
            self.assertEqual([g.started_at for g in reader.gaps(after=later)], [later])

    def test_older_spooled_clock_rollback_is_ingested_and_acknowledged(self):
        writer = Writer()
        self.addCleanup(writer.close)
        now = datetime.now(UTC)
        later = now + timedelta(seconds=30)
        gap = later.isoformat(), now.isoformat()
        writer.write_gaps([gap])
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
                    "INSERT, SELECT(event_id, capture_pending), UPDATE(status, route, "
                    "public_html, account_id, details, body_stored, capture_pending) "
                    "ON request_activity.events",
                    "SELECT, INSERT, UPDATE, DELETE ON request_activity.producers",
                    "UPDATE(capture_pending, body_pending), SELECT(capture_pending) "
                    "ON request_activity.deletions",
                    "SELECT(event_id) ON request_activity.deletions",
                    "INSERT, UPDATE(last_at), SELECT(started_at,last_at) "
                    "ON request_activity.capture_gaps",
                ),
                "READER": (
                    "SELECT ON request_activity.events, "
                    "request_activity.capture_gaps, request_activity.producers",
                ),
                "DELETION": (
                    "DELETE, SELECT(event_id,body_stored,capture_pending) ON "
                    "request_activity.events",
                    "SELECT, UPDATE ON request_activity.cleanup_position",
                    "INSERT, SELECT, UPDATE(body_pending,capture_pending) "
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
                    event = self.event(datetime.now(UTC))
                    writer.begin([event])
                    writer.heartbeat(uuid4(), datetime.now(UTC))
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
                    with self.assertRaises(psycopg.errors.RaiseException):
                        writer.connection.execute(
                            "UPDATE request_activity.events SET status=500"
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
