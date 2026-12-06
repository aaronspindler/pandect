"""Dedicated PostgreSQL storage for operational request records."""

import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from ipaddress import IPv6Address, ip_address
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

SCHEMA_VERSION = 2
EVENTS = sql.Identifier("request_activity", "events")
FINGERPRINT_PATTERN = re.compile(r"v[1-9][0-9]{0,8}:[0-9a-f]{64}")
MAX_RETAINED_EVENTS = 1_000_000
RETENTION_BATCH_SIZE = 5000
RETENTION_BATCH_COUNT = 10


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


def _install_capacity(connection):
    # Freeze event writes while initializing from previously retained records.
    connection.execute("LOCK TABLE request_activity.events IN SHARE ROW EXCLUSIVE MODE")
    connection.execute("""
        CREATE TABLE request_activity.capacity (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            retained_rows bigint NOT NULL CHECK (retained_rows >= 0)
        )
        """)
    connection.execute("""
        INSERT INTO request_activity.capacity (retained_rows)
        SELECT count(*) FROM request_activity.events
        """)
    connection.execute(
        sql.SQL("""
            CREATE FUNCTION request_activity.bound_retained_events()
            RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $$
            DECLARE
                changed bigint;
            BEGIN
                SELECT count(*) INTO changed FROM changed_events;
                IF TG_OP = 'DELETE' THEN
                    changed := -changed;
                END IF;
                IF changed <> 0 THEN
                    UPDATE request_activity.capacity
                    SET retained_rows = retained_rows + changed
                    WHERE singleton AND (
                        changed < 0 OR retained_rows <= {maximum} - changed
                    );
                    IF NOT FOUND THEN
                        RAISE EXCEPTION USING ERRCODE = '53000',
                            MESSAGE = 'Request activity retention capacity reached';
                    END IF;
                END IF;
                RETURN NULL;
            END;
            $$
            """).format(maximum=sql.Literal(MAX_RETAINED_EVENTS))
    )
    connection.execute("""
        REVOKE EXECUTE ON FUNCTION request_activity.bound_retained_events() FROM PUBLIC
        """)
    connection.execute("""
        CREATE TRIGGER count_retained_inserts
        AFTER INSERT ON request_activity.events REFERENCING NEW TABLE AS changed_events
        FOR EACH STATEMENT EXECUTE FUNCTION request_activity.bound_retained_events()
        """)
    connection.execute("""
        CREATE TRIGGER count_retained_deletes
        AFTER DELETE ON request_activity.events REFERENCING OLD TABLE AS changed_events
        FOR EACH STATEMENT EXECUTE FUNCTION request_activity.bound_retained_events()
        """)


def initialize_schema():
    """Install or upgrade the independently managed schema before ingest starts."""
    try:
        with _connect("MIGRATION") as connection, connection.transaction():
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
            if revision:
                if revision["version"] == 1:
                    _install_capacity(connection)
                    connection.execute(
                        "UPDATE request_activity.schema_revision SET version = %s",
                        (SCHEMA_VERSION,),
                    )
                elif revision["version"] != SCHEMA_VERSION:
                    raise StoreUnavailable(
                        "The request activity database has an unsupported schema."
                    )
                return
            connection.execute("""
                CREATE TABLE request_activity.events (
                    event_id uuid PRIMARY KEY,
                    occurred_at timestamptz NOT NULL,
                    method text NOT NULL CHECK (method ~ '^[A-Z]{1,16}$'),
                    status smallint CHECK (status BETWEEN 100 AND 599),
                    route text NOT NULL CHECK (route ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
                    ip inet,
                    fingerprint text
                        CHECK (fingerprint ~ '^v[1-9][0-9]{0,8}:[0-9a-f]{64}$'),
                    public_html boolean NOT NULL
                )
                """)
            connection.execute("""
                CREATE INDEX events_time
                ON request_activity.events (occurred_at DESC, event_id DESC)
                """)
            connection.execute("""
                CREATE INDEX events_ip_time
                ON request_activity.events (ip, occurred_at DESC, event_id DESC)
                WHERE ip IS NOT NULL
                """)
            connection.execute("""
                CREATE INDEX events_fingerprint_time
                ON request_activity.events
                    (fingerprint, occurred_at DESC, event_id DESC)
                WHERE fingerprint IS NOT NULL
                """)
            connection.execute("""
                CREATE INDEX events_public_time
                ON request_activity.events (occurred_at) WHERE public_html
                """)
            _install_capacity(connection)
            connection.execute(
                "INSERT INTO request_activity.schema_revision (version) VALUES (%s)",
                (SCHEMA_VERSION,),
            )
    except psycopg.Error:
        raise StoreUnavailable(
            "The request activity schema could not be initialized."
        ) from None


def prune_expired(days):
    """Expire a bounded batch of records using the separate maintenance role."""
    if not 1 <= days <= 365:
        raise ValueError("Request activity retention must be between 1 and 365 days.")
    cutoff = datetime.now(UTC) - timedelta(days=days)
    removed = 0
    try:
        with _connect("RETENTION") as connection:
            for _ in range(RETENTION_BATCH_COUNT):
                count = connection.execute(
                    """
                    WITH expired AS (
                        SELECT event_id FROM request_activity.events
                        WHERE occurred_at < %s
                        ORDER BY occurred_at, event_id
                        LIMIT %s
                    )
                    DELETE FROM request_activity.events AS event
                    USING expired WHERE event.event_id = expired.event_id
                    """,
                    (cutoff, RETENTION_BATCH_SIZE),
                ).rowcount
                removed += count
                if count < RETENTION_BATCH_SIZE:
                    break
            pending = connection.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM request_activity.events WHERE occurred_at < %s
                ) AS pending
                """,
                (cutoff,),
            ).fetchone()["pending"]
    except psycopg.Error:
        raise StoreUnavailable("Request activity retention could not run.") from None
    return removed, pending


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
            grants = connection.execute("""
                SELECT has_schema_privilege('request_activity', 'USAGE')
                   AND has_table_privilege('request_activity.events', 'INSERT')
                       AS ready,
                   (
                       SELECT count(*) = 2 FROM pg_catalog.pg_trigger
                       WHERE tgrelid = 'request_activity.events'::regclass
                         AND tgname IN (
                             'count_retained_inserts', 'count_retained_deletes'
                         )
                         AND tgenabled IN ('O', 'A')
                   ) AS bounded
                """).fetchone()
        if not grants["ready"]:
            self.close()
            raise StoreUnavailable("The request activity writer needs insert access.")
        if not grants["bounded"]:
            self.close()
            raise StoreUnavailable("Initialize the bounded request activity schema.")

    def write(self, events):
        with (
            self._connected() as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            cursor.execute("SET LOCAL synchronous_commit = on")
            cursor.execute(
                """
                INSERT INTO request_activity.events
                    (event_id, occurred_at, method, status, route, ip,
                     fingerprint, public_html)
                SELECT * FROM unnest(
                    %(event_id)s::uuid[], %(occurred_at)s::timestamptz[],
                    %(method)s::text[], %(status)s::smallint[], %(route)s::text[],
                    %(ip)s::inet[], %(fingerprint)s::text[], %(public_html)s::boolean[]
                )
                ON CONFLICT DO NOTHING
                """,
                {
                    field: [event[field] for event in events]
                    for field in (
                        "event_id",
                        "occurred_at",
                        "method",
                        "status",
                        "route",
                        "ip",
                        "fingerprint",
                        "public_html",
                    )
                },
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


@dataclass(frozen=True)
class LookupPage:
    rows: tuple[RequestRecord, ...]
    first_seen: datetime | None
    last_seen: datetime | None
    next_cursor: tuple[datetime, UUID] | None


@dataclass(frozen=True)
class VersionCounts:
    version: str
    distinct_fingerprints: int
    repeat_fingerprints: int


@dataclass(frozen=True)
class RepeatSummary:
    start_date: date
    end_date: date
    eligible_requests: int
    unknown_fingerprints: int
    versions: tuple[VersionCounts, ...]
    latest_record_at: datetime | None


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
                       fingerprint, public_html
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

    def repeat_summary(self, *, end_date=None):
        end_date = end_date or datetime.now(UTC).date()
        start_date = end_date - timedelta(days=29)
        after = datetime.combine(start_date, time.min, UTC)
        before = datetime.combine(end_date, time.max, UTC)
        summary = self._select(
            """
                SELECT split_part(fingerprint, ':', 1) AS version,
                       sum(requests)::bigint AS requests,
                       count(fingerprint) AS distinct_fingerprints,
                       count(fingerprint) FILTER (WHERE repeated) AS repeat_fingerprints
                FROM (
                    SELECT fingerprint, count(*) AS requests,
                           min((occurred_at AT TIME ZONE 'UTC')::date)
                               < max((occurred_at AT TIME ZONE 'UTC')::date) AS repeated
                    FROM request_activity.events
                    WHERE public_html AND occurred_at BETWEEN %s AND %s
                    GROUP BY fingerprint
                ) AS observations
                GROUP BY 1 ORDER BY 1
                """,
            (after, before),
        )
        latest = self._select("""
            SELECT occurred_at FROM request_activity.events
            ORDER BY occurred_at DESC, event_id DESC LIMIT 1
            """)
        return RepeatSummary(
            start_date=start_date,
            end_date=end_date,
            eligible_requests=sum(group["requests"] for group in summary),
            unknown_fingerprints=sum(
                group["requests"] for group in summary if not group["version"]
            ),
            versions=tuple(
                VersionCounts(
                    group["version"],
                    group["distinct_fingerprints"],
                    group["repeat_fingerprints"],
                )
                for group in summary
                if group["version"] is not None
            ),
            latest_record_at=latest[0]["occurred_at"] if latest else None,
        )
