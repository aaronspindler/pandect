"""Dedicated PostgreSQL storage for operational request records."""

import json
import os
import re
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from importlib import import_module
from ipaddress import IPv6Address, ip_address
from uuid import UUID

import psycopg
from django.db import connections
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row, tuple_row

HEARTBEAT_GRACE = timedelta(seconds=45)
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


def _destination(params):
    # A service file supplies its own defaults. With a service, require
    # identical explicit overrides instead of guessing what the file contains.
    service = params.get("service", os.environ.get("PGSERVICE"))
    endpoint = (
        ("host", "PGHOST", ""),
        ("hostaddr", "PGHOSTADDR", ""),
        ("port", "PGPORT", "5432"),
        ("load_balance_hosts", "PGLOADBALANCEHOSTS", "disable"),
    )
    return (
        params["dbname"],
        service,
        *(
            params.get(key, None if service else os.environ.get(env) or default)
            for key, env, default in endpoint
        ),
    )


def _connection_info(role):
    # A legacy deployment may have only its reader or writer credentials on a
    # given service. Never direct a missing role to another database.
    role_dsns = {
        name: os.environ.get(f"PANDECT_REQUEST_ACTIVITY_{name}_DSN", "")
        for name in ("READER", "WRITER", "DELETION", "MIGRATION")
    }
    common = os.environ.get("PANDECT_REQUEST_ACTIVITY_DSN")
    if common or any(role_dsns.values()):
        dsn = role_dsns[role] or common
        try:
            if dsn:
                configured = [
                    conninfo_to_dict(value)
                    for value in (common, *role_dsns.values())
                    if value
                ]
                if (
                    all(
                        params.get("user") and params.get("dbname")
                        for params in configured
                    )
                    and len({_destination(params) for params in configured}) == 1
                ):
                    return dsn
        except psycopg.Error:
            pass
        raise StoreUnavailable(
            "The request activity database connection is not configured."
        )
    db = connections["default"].settings_dict
    return make_conninfo(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"],
    )


def _connect(role):
    options = "-c statement_timeout=5000 -c lock_timeout=1000 -c TimeZone=UTC"
    if role == "READER":
        options += " -c default_transaction_read_only=on"
    try:
        # Server-side timeouts cannot reach a client across a dead TCP path.
        # Probe idle sockets and bound unacknowledged writes where supported.
        params = {
            "keepalives": "1",
            "keepalives_idle": "10",
            "keepalives_interval": "5",
            "keepalives_count": "3",
            "tcp_user_timeout": "25000",
        } | conninfo_to_dict(_connection_info(role))
        # A standby can have both stale deletion markers and an unrelated
        # process list. Pin readers to the primary and require writable sessions
        # even for the read phase of offline file deletion.
        params.update(
            connect_timeout="5",
            options=options,
            target_session_attrs="primary" if role == "READER" else "read-write",
        )
        return psycopg.connect(
            **params,
            autocommit=True,
            row_factory=dict_row,
        )
    except psycopg.Error:
        raise StoreUnavailable(
            "The request activity database is unavailable."
        ) from None


def initialize_schema():
    """Apply the same schema migration to an operator-managed audit database."""
    migration = import_module("request_activity.migrations.0001_initial")
    try:
        with _connect("MIGRATION") as connection, connection.transaction():
            with connection.cursor(row_factory=tuple_row) as cursor:
                migration.upgrade(cursor)
    except psycopg.Error, ValueError:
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
    """Persist request starts and completions using one connection per writer."""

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

    def begin(self, events):
        self._record(events, pending=True)

    def write(self, events):
        self._record(events, pending=False)

    def _record(self, events, *, pending):
        if not events:
            return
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
            values["pending"] = pending
            connection.execute(
                """
                INSERT INTO request_activity.events
                    (event_id, occurred_at, method, status, route, ip,
                     fingerprint, public_html, account_id, details, path_preview,
                     body_stored, capture_pending)
                SELECT batch.*, %(pending)s FROM unnest(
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

            if not pending:
                # A second statement sees a concurrent begin committed while INSERT
                # was waiting on the UUID. Repeated complete records stay immutable.
                connection.execute(
                    """
                    UPDATE request_activity.events e
                    SET status = v.status, route = v.route,
                        public_html = v.public_html, account_id = v.account_id,
                        details = v.details, body_stored = v.has_body,
                        capture_pending = false
                    FROM unnest(%(event_id)s::uuid[], %(status)s::smallint[],
                                %(route)s::text[], %(public_html)s::boolean[],
                                %(account_id)s::uuid[], %(details)s::json[],
                                %(body_stored)s::boolean[])
                         AS v(id, status, route, public_html, account_id,
                              details, has_body)
                    WHERE e.event_id = v.id AND e.capture_pending
                    """,
                    values,
                )
                # The record may have been deleted while its body was being
                # captured. Schedule that file for deletion exactly once.
                connection.execute(
                    """
                    UPDATE request_activity.deletions d
                    SET body_pending = v.has_body, capture_pending = false
                    FROM unnest(%(event_id)s::uuid[], %(body_stored)s::boolean[])
                         AS v(id, has_body)
                    WHERE d.event_id = v.id AND d.capture_pending
                    """,
                    values,
                )

    def heartbeat(self, producer, now, queued_count=0, queued_oldest_at=None):
        with self._connected() as connection, connection.transaction():
            # A dead database session signals a crash even between heartbeats.
            # Keep observing stale live producers until they move or recover.
            connection.execute(
                """
                WITH gone AS (
                    DELETE FROM request_activity.producers p
                    WHERE NOT EXISTS (SELECT 1 FROM pg_stat_activity a
                                      WHERE a.pid = p.backend_pid
                                        AND a.application_name='pandect-audit/' || p.id)
                    RETURNING heartbeat_at
                ), lost AS (
                    SELECT heartbeat_at FROM gone
                    UNION SELECT heartbeat_at FROM request_activity.producers
                          WHERE heartbeat_at < %s
                )
                INSERT INTO request_activity.capture_gaps AS gaps (started_at, last_at)
                    SELECT least(heartbeat_at, %s), max(greatest(heartbeat_at, %s))
                    FROM lost GROUP BY 1
                ON CONFLICT (started_at) DO UPDATE
                    SET last_at = greatest(gaps.last_at, excluded.last_at)
                """,
                (now - HEARTBEAT_GRACE, now, now),
            )
            connection.execute(
                "SELECT set_config('application_name', %s, false)",
                (f"pandect-audit/{producer}",),
            )
            connection.execute(
                """
                INSERT INTO request_activity.producers
                    (id, backend_pid, heartbeat_at, queued_count, queued_oldest_at)
                VALUES (%s, pg_backend_pid(), %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET backend_pid=excluded.backend_pid,
                    heartbeat_at=excluded.heartbeat_at,
                    queued_count=excluded.queued_count,
                    queued_oldest_at=excluded.queued_oldest_at
                """,
                (producer, now, queued_count, queued_oldest_at),
            )

    def retire(self, producer):
        with self._connected() as connection:
            connection.execute(
                "DELETE FROM request_activity.producers WHERE id = %s", (producer,)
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

    def health(self):
        return self._select(
            """
            SELECT min(heartbeat_at) AS heartbeat_at,
                   coalesce(bool_or(heartbeat_at < now() - %s OR NOT EXISTS
                       (SELECT 1 FROM pg_stat_activity a WHERE a.pid=p.backend_pid
                        AND a.application_name='pandect-audit/' || p.id)),
                       true)
                       AS stale,
                   coalesce(sum(queued_count),0)::bigint AS queued_count,
                   min(queued_oldest_at) AS queued_oldest_at,
                   (SELECT max(last_at) FROM request_activity.capture_gaps)
                       AS last_gap_at
            FROM request_activity.producers p
            """,
            (HEARTBEAT_GRACE,),
        )[0]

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
                       json_strip_nulls(json_build_object('path', path_preview,
                           'outcome', CASE WHEN capture_pending THEN 'pending' END))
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
                """SELECT body_pending, capture_pending FROM request_activity.deletions
                   WHERE event_id = %s FOR UPDATE NOWAIT""",
                (event_id,),
            ).fetchone()
            if not pending or not (
                pending["body_pending"] or pending["capture_pending"]
            ):
                return
            receipt.enter_context(
                erasing_retained_body(
                    event_id, capture_pending=pending["capture_pending"]
                )
            )
            connection.execute(
                """UPDATE request_activity.deletions
                   SET body_pending = false, capture_pending = false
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
                       RETURNING body_stored, capture_pending""",
                    (event_id,),
                ).fetchone()
                if removed is None:
                    return False
                connection.execute(
                    """INSERT INTO request_activity.deletions
                       (event_id, body_pending, capture_pending) VALUES (%s, %s, %s)
                       ON CONFLICT (event_id) DO UPDATE
                       SET body_pending = excluded.body_pending,
                           capture_pending = excluded.capture_pending""",
                    (event_id, removed["body_stored"], removed["capture_pending"]),
                )
            if removed["body_stored"] or removed["capture_pending"]:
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


def retry_deleted_bodies(limit=250):
    """Attempt a bounded page and advance past unavailable bodies for later retry."""
    try:
        with _connect("DELETION") as connection:
            cursor = connection.execute(
                "SELECT deleted_at, event_id FROM request_activity.cleanup_position"
            ).fetchone()
            after = (
                (cursor["deleted_at"], cursor["event_id"])
                if cursor["event_id"]
                else None
            )
            for position in (after, None) if after else (None,):
                where = " AND (deleted_at, event_id) > (%s, %s)" if position else ""
                rows = connection.execute(
                    "SELECT deleted_at, event_id FROM request_activity.deletions "
                    f"WHERE (body_pending OR capture_pending){where} "
                    "ORDER BY deleted_at, event_id LIMIT %s",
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
            connection.execute(
                "UPDATE request_activity.cleanup_position "
                "SET deleted_at=%s, event_id=%s",
                next_position or (None, None),
            )
            return len(rows) - failures, failures
    except psycopg.Error:
        raise StoreUnavailable(
            "Request activity body cleanup is unavailable."
        ) from None


def orphan_body_files(candidates):
    """Keep finalized bodies for retained requests and proof for pending deletions."""
    try:
        with _connect("DELETION") as connection:
            rows = connection.execute(
                """SELECT id, suffix
                   FROM unnest(%s::uuid[], %s::text[]) AS candidate(id, suffix)
                   WHERE NOT EXISTS (
                       SELECT 1 FROM request_activity.events
                       WHERE event_id = candidate.id
                         AND candidate.suffix = 'body'
                         AND (body_stored OR capture_pending)
                   ) AND NOT EXISTS (
                       SELECT 1 FROM request_activity.deletions
                       WHERE event_id = candidate.id
                         AND (body_pending OR capture_pending)
                   )""",
                ([item[0] for item in candidates], [item[1] for item in candidates]),
            ).fetchall()
            return [(row["id"], row["suffix"]) for row in rows]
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


def require_bodyless_history():
    """Only initialize missing storage offline if no request may still have bytes."""
    try:
        with _connect("DELETION") as connection, connection.transaction():
            # Metadata-only installations may need to scan their entire history.
            connection.execute("SET LOCAL statement_timeout = '30min'")
            referenced = connection.execute("""
                SELECT EXISTS (SELECT 1 FROM request_activity.events
                               WHERE body_stored OR capture_pending)
                    OR EXISTS (SELECT 1 FROM request_activity.deletions
                               WHERE body_pending OR capture_pending) AS expected
                """).fetchone()["expected"]
    except psycopg.Error:
        raise StoreUnavailable(
            "Request body references could not be checked."
        ) from None
    if referenced:
        raise StoreUnavailable(
            "Restore the request body volume before running cleanup."
        )
