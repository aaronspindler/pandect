"""Shared preparation progress for retained batches."""

from datetime import datetime

from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError


def preparation_error_code(error):
    if isinstance(error, AnalysisError) or (
        isinstance(error, ValidationError)
        and getattr(error, "code", "") == "source_material_limit"
    ):
        return error.code
    return "source_unavailable"


def save_source_cursor(batch, row, time_field, **ordering):
    """Keep the ordering keys after a row disappears from a later page."""
    batch.source_cursor = row.pk
    if batch.scope.get("analysis_version"):
        moment = getattr(row, time_field)
        batch.source_checkpoint = {
            "time": moment.isoformat() if moment else None
        } | ordering


def retained_cursor_time(batch):
    value = batch.source_checkpoint["time"]
    return datetime.fromisoformat(value) if value else None
