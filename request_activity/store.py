"""Dedicated PostgreSQL storage for operational request records."""

import json
import os
import re
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from ipaddress import IPv6Address, ip_address
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

SCHEMA_VERSION = 3
EVENTS = sql.Identifier("request_activity", "events")
FINGERPRINT_PATTERN = re.compile(r"v[1-9][0-9]{0,8}:[0-9a-f]{64}")
WRITE_LOCK = 1645204999


class StoreUnavailable(Exception):
    """Safe error for a missing or unavailable telemetry store."""


def normalize_ip(value):
    try:
        address = ip_address(value.strip())
    except AttributeError, ValueError:
        raise ValueError("Enter an IPv4 or IPv6 address.") from None
    if isinstance(address, IPv6Address):
        if address.scope_id is not None:
            raise ValueError("Enter an IPv4 or IPv6 address without a scope ID.")
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
    return str(address)


def normalize_fingerprint(value):
    if not isinstance(value, str):
        raise ValueError("Enter a complete versioned fingerprint.")
    value = value.strip().lower()
    if not FINGERPRINT_PATTERN.fullmatch(value):
        raise ValueError("Enter a complete versioned fingerprint.")
    return value


def _connection_info(role):
    dsn = os.environ.get(f"PANDECT_REQUEST_ACTIVITY_{role}_DSN", "")
    try:
        values = conninfo_to_dict(dsn)
    except psycopg.Error:
        raise StoreUnavailable(
            "The request activity database connection is not configured."
        ) from None
    if not values.get("dbname") or not values.get("user"):
        raise StoreUnavailable(
            "The request activity database connection is not configured."
        )
    if values["dbname"] == os.environ.get("POSTGRES_DB", "pandect"):
        raise StoreUnavailable(
            "Request activity requires a database separate from Pandect."
        )
    return dsn


def _connect(role):
    options = "-c statement_timeout=5000 -c lock_timeout=1000 -c TimeZone=UTC"
    if role == "READER":
        options += " -c default_transaction_read_only=on"
    try:
        return psycopg.connect(
            _connection_info(role),
            autocommit=True,
            connect_timeout=5,
            options=options,
            row_factory=dict_row,
        )
    except psycopg.Error:
        raise StoreUnavailable(
            "The request activity database is unavailable."
        ) from None


def initialize_schema():
    """Install or upgrade the separate audit database in one transaction."""
    try:
        with _connect("MIGRATION") as connection, connection.transaction():
            # Building an index over existing history can outlast a web lookup.
            connection.execute("SET LOCAL statement_timeout = '30min'")
            connection.execute("SELECT pg_advisory_xact_lock(1645204998)")
            connection.execute("CREATE SCHEMA IF NOT EXISTS request_activity")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS request_activity.schema_revision (
                    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
                    version integer NOT NULL
                )
                """)
            revision = connection.execute(
                "SELECT version FROM request_activity.schema_revision"
            ).fetchone()
            if revision and revision["version"] == SCHEMA_VERSION:
                return
            if revision and revision["version"] not in (1, 2):
                raise StoreUnavailable("Unsupported request activity schema revision.")
            if not revision:
                connection.execute("""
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
                connection.execute("""
                    CREATE INDEX events_time
                    ON request_activity.events (occurred_at DESC, event_id DESC)
                    """)
                for column in ("ip", "fingerprint"):
                    connection.execute(
                        sql.SQL("""
                            CREATE INDEX {index} ON request_activity.events
                                ({col}, occurred_at DESC, event_id DESC)
                                WHERE {col} IS NOT NULL
                            """).format(
                            index=sql.Identifier(f"events_{column}_time"),
                            col=sql.Identifier(column),
                        )
                    )
            elif revision["version"] == 2:
                for trigger in ("count_retained_inserts", "count_retained_deletes"):
                    connection.execute(
                        sql.SQL("DROP TRIGGER {} ON request_activity.events").format(
                            sql.Identifier(trigger)
                        )
                    )
                connection.execute(
                    "DROP FUNCTION request_activity.bound_retained_events()"
                )
                connection.execute("DROP TABLE request_activity.capacity")
            connection.execute("""
                ALTER TABLE request_activity.events ADD COLUMN account_id uuid,
                    ADD COLUMN path_preview text, ADD COLUMN details json,
                    ADD COLUMN body_stored boolean NOT NULL DEFAULT false
                """)
            connection.execute("""
                CREATE INDEX events_account_time ON request_activity.events
                    (account_id, occurred_at DESC, event_id DESC)
                    WHERE account_id IS NOT NULL
                """)
            connection.execute("""
                CREATE TABLE request_activity.deletions (
                    event_id uuid PRIMARY KEY,
                    deleted_at timestamptz NOT NULL DEFAULT now(),
                    body_pending boolean NOT NULL
                )
                """)
            connection.execute("""
                CREATE INDEX deletions_pending ON request_activity.deletions
                    (deleted_at, event_id) WHERE body_pending
                """)
            connection.execute("""
                CREATE TABLE request_activity.capture_gaps (
                    started_at timestamptz PRIMARY KEY,
                    last_at timestamptz NOT NULL CHECK (last_at >= started_at)
                )
                """)
            connection.execute(
                """INSERT INTO request_activity.schema_revision (version) VALUES (%s)
                   ON CONFLICT (singleton) DO UPDATE SET version = excluded.version""",
                (SCHEMA_VERSION,),
            )
    except psycopg.Error:
        raise StoreUnavailable(
            "The request activity schema could not be initialized."
        ) from None


def _path_preview(details):
    # Keep list reads small and printable, independent of the complete audit detail.
    path = (details or {}).get("path")
    if path is None:
        return None
    return "".join(c if c.isprintable() else "�" for c in path[:256])


class Writer:
    """Commit a whole spool batch before the caller acknowledges its IDs."""

    def __init__(self):
        _connection_info("WRITER")
        self.connection = None

    @contextmanager
    def _connected(self):
        try:
            if self.connection is None:
                self.connection = _connect("WRITER")
            yield self.connection
        except psycopg.Error:
            self.close()
            raise StoreUnavailable(
                "The request activity writer is unavailable."
            ) from None

    def verify(self):
        with self._connected() as connection:
            ready = connection.execute("""
                SELECT has_schema_privilege('request_activity', 'USAGE')
                  AND has_table_privilege('request_activity.events', 'INSERT')
                  AND has_column_privilege(
                      'request_activity.deletions', 'event_id', 'SELECT'
                  ) AND has_table_privilege('request_activity.capture_gaps', 'INSERT')
                  AND has_column_privilege(
                      'request_activity.capture_gaps', 'last_at', 'UPDATE'
                  ) AND has_column_privilege(
                      'request_activity.capture_gaps', 'last_at', 'SELECT'
                  ) AND has_column_privilege(
                      'request_activity.capture_gaps', 'started_at', 'SELECT'
                  )
                  AS ready
                """).fetchone()["ready"]
        if not ready:
            self.close()
            raise StoreUnavailable(
                "Initialize the audit schema and grant writer access."
            )

    def write(self, events):
        with self._connected() as connection, connection.transaction():
            connection.execute("SET LOCAL synchronous_commit = on")
            # A deletion committed while an earlier insert is still queued must win.
            # Use a separate statement to acquire the lock before the INSERT snapshot.
            connection.execute("SELECT pg_advisory_xact_lock_shared(%s)", (WRITE_LOCK,))
            fields = (
                "event_id",
                "occurred_at",
                "method",
                "status",
                "route",
                "ip",
                "fingerprint",
                "public_html",
                "account_id",
            )
            values = {field: [e.get(field) for e in events] for field in fields}
            values["details"] = [
                json.dumps(e["details"], ensure_ascii=True, separators=(",", ":"))
                if "details" in e
                else None
                for e in events
            ]
            values["paths"] = [_path_preview(e.get("details")) for e in events]
            values["body_stored"] = [
                e.get("details", {}).get("body", {}).get("state")
                in {"complete", "partial"}
                for e in events
            ]
            connection.execute(
                """
                INSERT INTO request_activity.events
                    (event_id, occurred_at, method, status, route, ip,
                     fingerprint, public_html, account_id, details, path_preview,
                     body_stored)
                SELECT batch.* FROM unnest(
                    %(event_id)s::uuid[], %(occurred_at)s::timestamptz[],
                    %(method)s::text[], %(status)s::smallint[], %(route)s::text[],
                    %(ip)s::inet[], %(fingerprint)s::text[], %(public_html)s::boolean[],
                    %(account_id)s::uuid[], %(details)s::json[], %(paths)s::text[],
                    %(body_stored)s::boolean[]
                ) AS batch(id, occurred, method, status, route, ip, fingerprint,
                           public_html, account_id, details, path_preview, body_stored)
                WHERE NOT EXISTS (SELECT 1 FROM request_activity.deletions AS d
                                  WHERE d.event_id = batch.id)
                ON CONFLICT DO NOTHING
                """,
                values,
            )

    def write_gaps(self, gaps):
        with self._connected() as connection, connection.transaction():
            connection.execute("SET LOCAL synchronous_commit = on")
            connection.execute(
                """
                INSERT INTO request_activity.capture_gaps AS gaps (started_at, last_at)
                SELECT least(first_seen, last_seen),
                       max(greatest(first_seen, last_seen))
                FROM unnest(%s::timestamptz[], %s::timestamptz[])
                    AS observed(first_seen, last_seen)
                GROUP BY least(first_seen, last_seen)
                ON CONFLICT (started_at) DO UPDATE
                SET last_at = greatest(gaps.last_at, excluded.last_at)
                """,
                ([g[0] for g in gaps], [g[1] for g in gaps]),
            )

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None


@dataclass(frozen=True)
class RequestRecord:
    event_id: UUID
    occurred_at: datetime
    method: str
    status: int | None
    route: str
    ip: str | None
    fingerprint: str | None
    public_html: bool
    account_id: UUID | None = None
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CaptureGap:
    started_at: datetime
    last_at: datetime


@dataclass(frozen=True)
class LookupPage:
    rows: tuple[RequestRecord, ...]
    first_seen: datetime | None
    last_seen: datetime | None
    next_cursor: tuple[datetime, UUID] | None


class Reader:
    def __enter__(self):
        self.connection = _connect("READER")
        return self

    def __exit__(self, *exc):
        self.connection.close()

    def _select(self, query, parameters=()):
        try:
            return self.connection.execute(query, parameters).fetchall()
        except psycopg.Error:
            raise StoreUnavailable("Request activity could not be read.") from None

    def lookup(
        self,
        *,
        ip=None,
        fingerprint=None,
        account_id=None,
        after=None,
        before=None,
        cursor=None,
        limit=50,
    ):
        if not 1 <= limit <= 100:
            raise ValueError("Choose a page size between 1 and 100.")
        filters = [sql.SQL("true")]
        values = []
        if ip is not None:
            filters.append(sql.SQL("ip = %s"))
            values.append(normalize_ip(ip))
        if fingerprint is not None:
            filters.append(sql.SQL("fingerprint = %s"))
            values.append(normalize_fingerprint(fingerprint))

        if account_id is not None:
            filters.append(sql.SQL("account_id = %s"))
            values.append(UUID(str(account_id)))

        first_seen = last_seen = None
        if values:
            where = sql.SQL(" AND ").join(filters)
            extrema = self._select(
                sql.SQL("""
                    SELECT
                        (SELECT occurred_at FROM {events} WHERE {where}
                         ORDER BY occurred_at, event_id LIMIT 1) AS first_seen,
                        (SELECT occurred_at FROM {events} WHERE {where}
                         ORDER BY occurred_at DESC, event_id DESC LIMIT 1) AS last_seen
                    """).format(events=EVENTS, where=where),
                values + values,
            )[0]
            first_seen, last_seen = extrema["first_seen"], extrema["last_seen"]

        if after is not None:
            filters.append(sql.SQL("occurred_at >= %s"))
            values.append(after)
        if before is not None:
            filters.append(sql.SQL("occurred_at < %s"))
            values.append(before)
        if cursor is not None:
            filters.append(sql.SQL("(occurred_at, event_id) < (%s, %s)"))
            values.extend(cursor)

        result = self._select(
            sql.SQL("""
                SELECT event_id, occurred_at, method, status, route, host(ip) AS ip,
                       fingerprint, public_html, account_id,
                       json_strip_nulls(json_build_object('path', path_preview))
                           AS details
                FROM {events} WHERE {where}
                ORDER BY occurred_at DESC, event_id DESC LIMIT %s
                """).format(events=EVENTS, where=sql.SQL(" AND ").join(filters)),
            [*values, limit + 1],
        )
        rows = tuple(RequestRecord(**row) for row in result[:limit])
        next_cursor = (
            (rows[-1].occurred_at, rows[-1].event_id) if len(result) > limit else None
        )
        return LookupPage(rows, first_seen, last_seen, next_cursor)

    def get(self, event_id):
        rows = self._select(
            """SELECT event_id, occurred_at, method, status, route, host(ip) AS ip,
                      fingerprint, public_html, account_id,
                      coalesce(details, '{}'::json) AS details
               FROM request_activity.events WHERE event_id = %s""",
            (UUID(str(event_id)),),
        )
        return RequestRecord(**rows[0]) if rows else None

    def gaps(self, *, after=None, before=None, limit=20):
        if not 1 <= limit <= 100:
            raise ValueError("Choose a page size between 1 and 100.")
        rows = self._select(
            """SELECT started_at, last_at FROM request_activity.capture_gaps
               WHERE (%s::timestamptz IS NULL OR last_at >= %s)
                 AND (%s::timestamptz IS NULL OR started_at < %s)
               ORDER BY started_at DESC LIMIT %s""",
            (after, after, before, before, limit),
        )
        return tuple(CaptureGap(**row) for row in rows)


def _cleanup_deleted_body(connection, event_id):
    from .bodies import erasing_retained_body

    # Hold the receipt across the durable commit. Locking the ledger row also
    # serializes deletion by a web request and a concurrent cleanup command.
    with ExitStack() as receipt:
        with connection.transaction():
            connection.execute("SET LOCAL synchronous_commit = on")
            pending = connection.execute(
                """SELECT body_pending FROM request_activity.deletions
                   WHERE event_id = %s FOR UPDATE NOWAIT""",
                (event_id,),
            ).fetchone()
            if not pending or not pending["body_pending"]:
                return
            receipt.enter_context(erasing_retained_body(event_id))
            connection.execute(
                """UPDATE request_activity.deletions SET body_pending = false
                   WHERE event_id = %s""",
                (event_id,),
            )


def delete_event(event_id):
    """Remove one event atomically with its permanent replay fence."""
    event_id = UUID(str(event_id))
    try:
        with _connect("DELETION") as connection:
            with connection.transaction():
                connection.execute("SET LOCAL synchronous_commit = on")
                connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK,))
                removed = connection.execute(
                    """DELETE FROM request_activity.events WHERE event_id = %s
                       RETURNING body_stored""",
                    (event_id,),
                ).fetchone()
                if removed is None:
                    return False
                connection.execute(
                    """INSERT INTO request_activity.deletions (event_id, body_pending)
                       VALUES (%s, %s)
                       ON CONFLICT (event_id) DO UPDATE
                       SET body_pending = excluded.body_pending""",
                    (event_id, removed["body_stored"]),
                )
            if removed["body_stored"]:
                try:
                    _cleanup_deleted_body(connection, event_id)
                except OSError, psycopg.errors.LockNotAvailable:
                    # Private files are now unreachable. The cleanup command retries.
                    pass
        return True
    except psycopg.Error:
        raise StoreUnavailable(
            "Request activity deletion could not be completed."
        ) from None


def retry_deleted_bodies(limit=250, *, after=None):
    """Attempt a bounded page and advance past unavailable bodies for later retry."""
    try:
        with _connect("DELETION") as connection:
            for position in (after, None) if after else (None,):
                where = " AND (deleted_at, event_id) > (%s, %s)" if position else ""
                rows = connection.execute(
                    "SELECT deleted_at, event_id FROM request_activity.deletions "
                    f"WHERE body_pending{where} ORDER BY deleted_at, event_id LIMIT %s",
                    (*(position or ()), limit),
                ).fetchall()
                if rows:
                    break
            failures = 0
            for row in rows:
                try:
                    _cleanup_deleted_body(connection, row["event_id"])
                except OSError, psycopg.errors.LockNotAvailable:
                    failures += 1
            next_position = (
                (rows[-1]["deleted_at"], rows[-1]["event_id"])
                if len(rows) == limit
                else None
            )
            return len(rows) - failures, failures, next_position
    except psycopg.Error:
        raise StoreUnavailable(
            "Request activity body cleanup is unavailable."
        ) from None


def orphan_body_ids(candidates, queued):
    """Find body IDs referenced by neither history nor a replayable pending event."""
    try:
        with _connect("DELETION") as connection:
            rows = connection.execute(
                """SELECT id FROM unnest(%s::uuid[]) AS candidate(id)
                   WHERE NOT EXISTS (
                       SELECT 1 FROM request_activity.events
                       WHERE event_id = candidate.id AND body_stored
                   ) AND NOT EXISTS (
                       SELECT 1 FROM request_activity.deletions
                       WHERE event_id = candidate.id AND body_pending
                   ) AND (
                       id != ALL(%s::uuid[]) OR EXISTS (
                           SELECT 1 FROM request_activity.deletions
                           WHERE event_id = candidate.id
                       )
                   )""",
                (list(candidates), list(queued)),
            ).fetchall()
            return {row["id"] for row in rows}
    except psycopg.Error:
        raise StoreUnavailable(
            "Request activity reconciliation is unavailable."
        ) from None


def reconcile_deleted_rows():
    """Honor the restored deletion ledger before presenting restored history."""
    try:
        with _connect("DELETION") as connection, connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK,))
            connection.execute("""
                DELETE FROM request_activity.events AS event
                USING request_activity.deletions AS d
                WHERE event.event_id = d.event_id
                """)
    except psycopg.Error:
        raise StoreUnavailable(
            "Restored request deletions could not be reconciled."
        ) from None
