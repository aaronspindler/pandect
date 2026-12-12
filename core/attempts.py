"""Prove that a token-fenced, multi-transaction job has lost its claim."""

from contextlib import contextmanager

from django.core.exceptions import ValidationError
from django.db import connection


@contextmanager
def worker_attempt(token):
    # Hold the session lock across commits, including time spent outside the
    # database. The row claim still decides which delivery can do the work.
    key = [str(token)]
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock_shared(hashtextextended(%s, 0))", key)
    session = connection.connection
    try:
        yield
    finally:
        # A disconnected session loses the lock. Its old token cannot publish
        # once recovery has rotated it under the domain row lock.
        if connection.connection is session:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_unlock_shared(hashtextextended(%s, 0))", key
                )


def verify_interruption(token, progress_at):
    """Caller holds the current job's row lock and will invalidate its token."""
    if not connection.in_atomic_block:
        raise RuntimeError("Recover attempts in a transaction.")
    if progress_at is None:
        raise ValidationError(
            "This attempt predates automatic recovery. Ask an operator to review it."
        )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", [str(token)]
        )
        if not cursor.fetchone()[0]:
            raise ValidationError(
                "Processing is still active. Check the progress again later."
            )
