"""Reserve work against a shared PostgreSQL fixed-window budget."""

from datetime import timedelta
from enum import IntEnum, unique
from uuid import uuid4

from django.db import DEFAULT_DB_ALIAS, connection, connections, transaction

from core.models.usage_budget import UsageBudget


@unique
class CapacityLock(IntEnum):
    ANALYSIS = 1
    SHERLOCK = 2
    CASE_MAINTENANCE = 3
    TEXT_STORAGE = 4
    MEDIA_STORAGE = 5
    MESSAGE_ATTACHMENT_STORAGE = 6


def lock_capacity(key, *, using=DEFAULT_DB_ALIAS, wait=True):
    """Serialize a capacity check and its write in the caller's transaction."""
    database = connections[using]
    if not database.in_atomic_block:
        raise RuntimeError("Capacity locks require a transaction.")
    operation = "pg_advisory_xact_lock" if wait else "pg_try_advisory_xact_lock"
    with database.cursor() as cursor:
        cursor.execute(f"SELECT {operation}(%s, %s)", [5278640, int(key)])
        return wait or cursor.fetchone()[0]


def reserve(scope, subject, *, amount=1, limit, window):
    """Return whether the amount fits the current window, atomically."""
    if not timedelta(0) < window <= timedelta(days=1):
        raise ValueError("Usage budget windows must be at most one day.")
    if not 0 < amount <= limit:
        return False
    table = connection.ops.quote_name(UsageBudget._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            INSERT INTO {table} AS budget (id, scope, subject, window_started_at, used)
            VALUES (%s, %s, %s,
                date_bin(%s, statement_timestamp(), TIMESTAMPTZ '2000-01-01 UTC'), %s)
            ON CONFLICT (scope, subject) DO UPDATE SET
                window_started_at = EXCLUDED.window_started_at,
                used = CASE WHEN budget.window_started_at < EXCLUDED.window_started_at
                    THEN EXCLUDED.used ELSE budget.used + EXCLUDED.used END
            WHERE budget.window_started_at < EXCLUDED.window_started_at
                OR (budget.window_started_at = EXCLUDED.window_started_at
                    AND budget.used <= %s)
            RETURNING id
            """,
            [uuid4(), scope, str(subject), window, amount, limit - amount],
        )
        allowed = cursor.fetchone() is not None
        if allowed:
            # Reclaim expired identities as a scope is used. Limit each cleanup
            # batch and skip rows being reused by a concurrent request.
            cursor.execute(
                f"""
                DELETE FROM {table} WHERE id IN (
                    SELECT id FROM {table} WHERE scope = %s AND window_started_at
                        < statement_timestamp() - interval '2 days'
                    ORDER BY window_started_at LIMIT 16 FOR UPDATE SKIP LOCKED
                )
                """,
                [scope],
            )
        return allowed


@transaction.atomic
def reserve_request(
    scope, actor_id, case_id, *, installation_limit, account_limit, case_limit, window
):
    """Charge one request in every scope or leave all three counters unchanged."""
    for dimension, subject, limit in (
        ("installation", "all", installation_limit),
        ("account", actor_id, account_limit),
        ("case", case_id, case_limit),
    ):
        if not reserve(f"{scope}-{dimension}", subject, limit=limit, window=window):
            transaction.set_rollback(True)
            return False
    return True
