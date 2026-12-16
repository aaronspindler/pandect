"""Bound local chat queries and verification of historical selections."""

from contextlib import contextmanager
from time import monotonic

from django.db import OperationalError, connection, transaction

from core.analysis.errors import AnalysisError

SQL_SECONDS = 3


@contextmanager
def timed_query(*, seconds=SQL_SECONDS, error_code="chat_budget_exhausted"):
    """Bound a batch of local SELECTs and respect any tighter operator timeout."""
    deadline = monotonic() + seconds

    def within_deadline(execute, sql, params, many, context):
        if monotonic() >= deadline:
            raise AnalysisError(error_code)
        return execute(sql, params, many, context)

    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "SELECT setting::int FROM pg_settings WHERE name = 'statement_timeout'"
            )
            previous = cursor.fetchone()[0]
            bound = int(seconds * 1000)
            changed = previous == 0 or previous > bound
            if changed:
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)", [f"{bound}ms"]
                )
            with connection.execute_wrapper(within_deadline):
                yield
            if monotonic() >= deadline:
                raise AnalysisError(error_code)
            if changed:
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    [f"{previous}ms"],
                )
    except OperationalError as error:
        if getattr(error.__cause__, "sqlstate", "") == "57014":
            raise AnalysisError(error_code) from None
        raise
