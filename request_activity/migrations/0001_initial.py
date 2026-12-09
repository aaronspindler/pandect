"""Install request history while retaining all rows from earlier standalone collectors."""

from django.db import migrations
from psycopg import sql

SCHEMA_VERSION = 4


def upgrade(cursor):
    # Building an index over existing history can outlast a web lookup.
    cursor.execute("SET LOCAL statement_timeout = '30min'")
    cursor.execute("SELECT pg_advisory_xact_lock(1645204998)")
    cursor.execute("CREATE SCHEMA IF NOT EXISTS request_activity")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS request_activity.schema_revision (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            version integer NOT NULL
        )
        """)
    cursor.execute("SELECT version FROM request_activity.schema_revision")
    revision = cursor.fetchone()
    if revision and revision[0] == SCHEMA_VERSION:
        return
    if revision and revision[0] not in (1, 2, 3):
        raise ValueError("Unsupported request activity schema revision.")
    if not revision:
        cursor.execute("""
            CREATE TABLE request_activity.events (
                event_id uuid PRIMARY KEY,
                occurred_at timestamptz NOT NULL,
                method text NOT NULL CHECK (method ~ '^[A-Z]{1,16}$'),
                status smallint CHECK (status BETWEEN 100 AND 599),
                route text NOT NULL
                    CHECK (route ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
                ip inet,
                fingerprint text CHECK (
                    fingerprint ~ '^v[1-9][0-9]{0,8}:[0-9a-f]{64}$'
                ),
                public_html boolean NOT NULL
            )
            """)
        cursor.execute("""
            CREATE INDEX events_time
            ON request_activity.events (occurred_at DESC, event_id DESC)
            """)
        for column in ("ip", "fingerprint"):
            cursor.execute(
                sql.SQL("""
                    CREATE INDEX {index} ON request_activity.events
                        ({col}, occurred_at DESC, event_id DESC)
                        WHERE {col} IS NOT NULL
                    """).format(
                    index=sql.Identifier(f"events_{column}_time"),
                    col=sql.Identifier(column),
                )
            )
    elif revision[0] == 2:
        for trigger in ("count_retained_inserts", "count_retained_deletes"):
            cursor.execute(
                sql.SQL("DROP TRIGGER {} ON request_activity.events").format(
                    sql.Identifier(trigger)
                )
            )
        cursor.execute(
            "DROP FUNCTION request_activity.bound_retained_events()"
        )
        cursor.execute("DROP TABLE request_activity.capacity")
    if not revision or revision[0] < 3:
        cursor.execute("""
            ALTER TABLE request_activity.events ADD COLUMN account_id uuid,
                ADD COLUMN path_preview text, ADD COLUMN details json,
                ADD COLUMN body_stored boolean NOT NULL DEFAULT false
            """)
        cursor.execute("""
            CREATE INDEX events_account_time ON request_activity.events
                (account_id, occurred_at DESC, event_id DESC)
                WHERE account_id IS NOT NULL
            """)
        cursor.execute("""
            CREATE TABLE request_activity.deletions (
                event_id uuid PRIMARY KEY,
                deleted_at timestamptz NOT NULL DEFAULT now(),
                body_pending boolean NOT NULL
            )
            """)
        cursor.execute("""
            CREATE INDEX deletions_pending ON request_activity.deletions
                (deleted_at, event_id) WHERE body_pending
            """)
        cursor.execute("""
            CREATE TABLE request_activity.capture_gaps (
                started_at timestamptz PRIMARY KEY,
                last_at timestamptz NOT NULL CHECK (last_at >= started_at)
            )
            """)
    cursor.execute("""
        ALTER TABLE request_activity.events
            ADD COLUMN capture_pending boolean NOT NULL DEFAULT false
    """)
    cursor.execute("""
        ALTER TABLE request_activity.deletions
            ADD COLUMN capture_pending boolean NOT NULL DEFAULT false
    """)
    cursor.execute("DROP INDEX request_activity.deletions_pending")
    cursor.execute("""
        CREATE INDEX deletions_pending ON request_activity.deletions
            (deleted_at, event_id) WHERE body_pending OR capture_pending
    """)
    cursor.execute("""
        CREATE INDEX capture_gaps_last ON request_activity.capture_gaps (last_at)
    """)
    # The writer can finalize a pending request once. Its completion-column
    # grants must not let it revise older, completed history.
    cursor.execute("""
        CREATE FUNCTION request_activity.require_pending_capture() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT OLD.capture_pending OR NEW.capture_pending THEN
                RAISE EXCEPTION 'A completed request cannot be changed';
            END IF;
            RETURN NEW;
        END
        $$
    """)
    cursor.execute("""
        CREATE TRIGGER finalize_capture BEFORE UPDATE ON request_activity.events
        FOR EACH ROW EXECUTE FUNCTION request_activity.require_pending_capture()
    """)
    cursor.execute("""
        CREATE TABLE request_activity.producers (
            id uuid PRIMARY KEY,
            backend_pid integer NOT NULL,
            heartbeat_at timestamptz NOT NULL,
            queued_count integer NOT NULL CHECK (queued_count >= 0),
            queued_oldest_at timestamptz
        )
    """)
    cursor.execute("""
        CREATE TABLE request_activity.cleanup_position (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            deleted_at timestamptz,
            event_id uuid,
            CHECK ((deleted_at IS NULL) = (event_id IS NULL))
        )
    """)
    cursor.execute("INSERT INTO request_activity.cleanup_position DEFAULT VALUES")
    cursor.execute(
        """INSERT INTO request_activity.schema_revision (version) VALUES (%s)
           ON CONFLICT (singleton) DO UPDATE SET version = excluded.version""",
        (SCHEMA_VERSION,),
    )


def install(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        upgrade(cursor)


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    # An application rollback keeps the private audit history.
    operations = [migrations.RunPython(install, migrations.RunPython.noop)]
