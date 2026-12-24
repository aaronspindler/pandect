"""Clock roles and source details for one page of recorded chronology."""

import re
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import (
    BooleanField,
    Case,
    DateField,
    DateTimeField,
    Exists,
    F,
    Func,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Cast, Concat, Replace, TruncDate
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.evidence.queries import scoped_evidence
from core.evidence.types import CALL_KINDS, COMMUNICATION_KINDS, LOCATION_KINDS
from phone.conversations import imported_contexts

DATE_ONLY_MESSAGE_PATTERN = (
    r"^(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{4}-?W[0-9]{2}(-?[1-7])?)$"
)


def timestamp_fields(kind, category):
    if category in ("all", "observed"):
        if kind in COMMUNICATION_KINDS:
            yield "occurred_at", "Occurred"
        elif kind in LOCATION_KINDS:
            yield "observed_at", "Observed"
    if category in ("all", "acquired"):
        yield "collected_at", "Collected"


def timestamp_records(queryset, case, kind, field):
    """Include known times while excluding date-only stored placeholders."""
    queryset = queryset.filter(**{f"{field}__isnull": False})
    if kind == "text-message" and field == "occurred_at":
        queryset = queryset.filter(~is_date_only_message(case))
    return queryset


def set_call_interval(row, start, duration):
    row["duration"] = duration
    if duration is not None:
        try:
            row["end_at"] = start + duration
        except OverflowError:
            row["end_out_of_range"] = True


def _export(row, case, document_id, source_row, zone, version):
    row["export_url"] = reverse(
        "core:evidence:detail",
        args=(case.pk, "document", document_id),
    )
    row["source_row"] = source_row
    row["clock_fields"].extend((("Export timezone", zone), ("Import parser", version)))


def _message_contexts(case):
    return imported_contexts(case).filter(
        Q(import_run__isnull=True) | Q(import_run__case=case),
        source_sha256=F("source_document__sha256"),
    )


def _date_only_contexts(case):
    # ISO calendar and week dates accepted by the message importer without
    # a time component. Its stored midnight is a parsing convention.
    return _message_contexts(case).filter(
        raw_timestamp__regex=DATE_ONLY_MESSAGE_PATTERN
    )


def date_only_messages(case):
    return _date_only_contexts(case).order_by().values("message_id")


def is_date_only_message(case, *, through=None):
    contexts = _date_only_contexts(case).filter(message_id=OuterRef("pk"))
    if through is not None:
        contexts = contexts.filter(created_at__lte=through)
    return Exists(contexts)


def message_source_calendar_day(case):
    """Read the literal ISO calendar or week date of a date-only CSV message."""
    valid_calendar = Func(
        F("raw_timestamp"),
        Value("date"),
        function="pg_input_is_valid",
        output_field=BooleanField(),
    )
    week = Replace("raw_timestamp", Value("-"), Value(""))
    week_with_day = Case(
        When(raw_timestamp__regex=r"W[0-9]{2}$", then=Concat(week, Value("1"))),
        default=week,
    )
    valid_week = Q(
        raw_timestamp__regex=r"^[0-9]{4}-?W(0[1-9]|[1-4][0-9]|5[0-3])(-?[1-7])?$"
    ) & ~Q(raw_timestamp__startswith="0000")
    day = Case(
        When(valid_calendar, then=Cast("raw_timestamp", DateField())),
        When(
            valid_week,
            then=Func(
                week_with_day,
                Value('IYYY"W"IWID'),
                function="to_date",
                output_field=DateField(),
            ),
        ),
        output_field=DateField(),
    )
    return Subquery(
        _date_only_contexts(case)
        .filter(primary_message_id=OuterRef("pk"))
        .order_by()
        .annotate(source_day=day)
        .values("source_day")[:1]
    )


def message_event_clock(case, *, through=None):
    """Treat an imported calendar date as an unknown instant in queries."""
    return Case(
        When(is_date_only_message(case, through=through), then=None),
        default=F("occurred_at"),
        output_field=DateTimeField(),
    )


def message_event_time(message):
    if "reported_at" in message.__dict__:
        return message.reported_at
    context = getattr(message, "communication_context", None)
    if (
        context
        and getattr(context, "case_id", None) == getattr(message, "case_id", None)
        and re.fullmatch(
            DATE_ONLY_MESSAGE_PATTERN, getattr(context, "raw_timestamp", "")
        )
    ):
        return None
    return getattr(message, "occurred_at", None)


def reported_message_day(message):
    """Return the calendar day as written in the message's retained export."""
    context = getattr(message, "communication_context", None)
    if not context or context.case_id != message.case_id:
        return None
    document = context.source_document
    if (
        context.message_id != message.pk
        or document.case_id != message.case_id
        or document.is_archived
        or document.sha256 != context.source_sha256
    ):
        return None
    raw = context.raw_timestamp
    try:
        if re.fullmatch(DATE_ONLY_MESSAGE_PATTERN, raw):
            return date.fromisoformat(raw)
        supplied = parse_datetime(raw)
        return supplied.date() if supplied else None
    except ValueError, OverflowError:
        return None


def reported_record_clock(source):
    """Return an explicit instant or a source calendar date, never a guessed time."""
    if source.kind == "text-message":
        instant = message_event_time(source.item)
        if not instant:
            day = reported_message_day(source.item)
            return None, day.isoformat() if day else None
    else:
        instant = getattr(source.item, "occurred_at", None)
    return instant.isoformat() if instant else None, None


def messages_on_recorded_day(queryset, case, day, *, tzinfo=None):
    # Imported date-only messages follow the source calendar day. Other
    # messages follow their reported time in the reader's selected timezone.
    year, week, weekday = day.isocalendar()
    dashed_week = f"{year:04d}-W{week:02d}"
    compact_week = f"{year:04d}W{week:02d}"
    spellings = [
        day.isoformat(),
        day.isoformat().replace("-", ""),
        f"{dashed_week}-{weekday}",
        f"{compact_week}{weekday}",
    ]
    if weekday == 1:
        spellings.extend((dashed_week, compact_week))
    date_only = _date_only_contexts(case).filter(message_id=OuterRef("pk"))
    # Match the SQL grouping used by message_recorded_days, including the
    # explicit case reporting zone. Narrow by indexed timestamps first.
    queryset = queryset.alias(reporting_day=TruncDate("occurred_at", tzinfo=tzinfo))
    timed = Q(reporting_day=day) & ~Exists(date_only)
    if day > date.min:
        timed &= Q(
            occurred_at__gte=datetime.combine(day - timedelta(days=1), time.min, UTC)
        )
    if day < date.max - timedelta(days=1):
        timed &= Q(
            occurred_at__lt=datetime.combine(day + timedelta(days=2), time.min, UTC)
        )
    return queryset.filter(
        timed | Exists(date_only.filter(raw_timestamp__in=spellings))
    )


def message_recorded_days(queryset, case, *, tzinfo=None, after=None, limit=None):
    """Select only the requested page of distinct recorded calendar days."""
    timed_day = TruncDate("occurred_at", tzinfo=tzinfo)
    dated = queryset.annotate(day=message_recorded_day(case, timed_day)).exclude(
        day=None
    )
    if after is not None:
        dated = dated.filter(day__gt=after)
    return list(dated.order_by("day").values_list("day", flat=True).distinct()[:limit])


def message_recorded_day(case, timed_day):
    # A malformed source calendar date must never become its placeholder instant.
    return Case(
        When(is_date_only_message(case), then=message_source_calendar_day(case)),
        default=timed_day,
        output_field=DateField(),
    )


def date_only_message_dates(case, message_ids):
    dates = {}
    for message_id, raw in (
        _date_only_contexts(case)
        .filter(message_id__in=message_ids)
        .order_by()
        .values_list("message_id", "raw_timestamp")
    ):
        try:
            dates[message_id] = date.fromisoformat(raw)
        except ValueError:
            dates[message_id] = None
    return dates


def attach_message_dates(case, messages):
    dates = date_only_message_dates(case, [message.pk for message in messages])
    for message in messages:
        message.date_only = message.pk in dates
        if message.date_only:
            message.recorded_day = dates[message.pk]
        else:
            message.recorded_day = (
                timezone.localdate(message.occurred_at) if message.occurred_at else None
            )


def attach_unplaced_dates(case, rows):
    messages = {row["id"]: row for row in rows if row["kind"] == "text-message"}
    for context in (
        _date_only_contexts(case)
        .filter(message_id__in=messages)
        .only(
            "message_id",
            "source_document_id",
            "raw_timestamp",
            "source_row",
            "parser_version",
            "timezone",
        )
    ):
        row = messages[context.message_id]
        try:
            row["source_date"] = date.fromisoformat(context.raw_timestamp)
        except ValueError:
            continue
        row["source_zone"] = context.timezone
        row["clock_fields"] = [("Message Date as supplied", context.raw_timestamp)]
        _export(
            row,
            case,
            context.source_document_id,
            context.source_row,
            context.timezone,
            context.parser_version,
        )


def _clock_note(raw, zone):
    try:
        reported = parse_datetime(raw)
        if reported and reported.utcoffset() is not None:
            local = reported.astimezone(ZoneInfo(zone))
            if reported.utcoffset() != local.utcoffset():
                return "Supplied offset differs from the export timezone."
    except ValueError, OverflowError, ZoneInfoNotFoundError:
        pass
    return ""


def _message_precision(raw):
    """Read only precision actually written in the source wall clock."""
    clock = re.match(
        r"^\d{4}(?:-\d{1,2}-\d{1,2}|\d{4}|-?W\d{2}(?:-?\d)?)[Tt ]"
        r"\d{1,2}(?::?(\d{1,2})(?::?(\d{1,2}))?)?([.,]\d+)?\s*(?:Z|[+-]|$)",
        raw,
    )
    if not clock:
        return ""
    if clock[3]:
        return "Fractional second"
    if clock[2]:
        return "Second"
    return "Minute" if clock[1] else "Hour"


def attach_daily_message_clocks(case, rows):
    messages = {row["id"]: row for row in rows if row["kind"] == "message"}
    for pk, raw, zone in (
        _message_contexts(case)
        .filter(message_id__in=messages)
        .values_list("message_id", "raw_timestamp", "timezone")
    ):
        messages[pk]["clock_note"] = _clock_note(raw, zone)
        messages[pk]["clock_precision"] = _message_precision(raw)


def _message_clocks(case, rows):
    contexts = (
        _message_contexts(case)
        .filter(message_id__in=rows)
        .only(
            "message_id",
            "source_document_id",
            "source_row",
            "parser_version",
            "timezone",
            "raw_timestamp",
            "source_context",
        )
    )
    for context in contexts:
        row = rows[context.message_id]
        raw = context.raw_timestamp
        row["clock_fields"] = [("Message Date as supplied", raw or "Unknown")]
        _export(
            row,
            case,
            context.source_document_id,
            context.source_row,
            context.timezone,
            context.parser_version,
        )
        row["clock_note"] = _clock_note(raw, context.timezone)
        if precision := _message_precision(raw):
            row["clock_fields"].append(("Source precision", precision))
        details = context.source_context
        raw_fields = details.get("raw_fields") if isinstance(details, dict) else None
        if isinstance(raw_fields, dict):
            for label in ("Delivered Date", "Read Date", "Edited Date", "Deleted Date"):
                value = raw_fields.get(label)
                if isinstance(value, str) and value:
                    row["clock_fields"].append((label + " as supplied", value[:255]))


def _vehicle_clocks(case, rows):
    observations = (
        scoped_evidence(case, "vehicle-location")
        .filter(
            pk__in=rows,
            import_batch__isnull=False,
        )
        .select_related("import_batch__document")
    )
    for observation in observations:
        # The immutable observation digest covers the row, the interpretation
        # and its parent document ID/hash. Do not retarget a changed export.
        if sha256(observation.original_bytes()).hexdigest() != observation.sha256:
            continue
        batch = observation.import_batch
        raw = observation.raw_row
        if not isinstance(raw, dict):
            continue
        row = rows[observation.pk]
        row["clock_fields"] = [
            ("Created Time as supplied", raw.get("Created Time") or "Unknown"),
            ("Source precision", "Second"),
        ]
        _export(
            row,
            case,
            batch.document_id,
            observation.source_row,
            batch.timezone,
            batch.parser_version,
        )
        if receipt := raw.get("Received Time"):
            row["clock_fields"].append(("Received Time as supplied", receipt))
        if (
            observation.received_at is not None
            and observation.received_at < observation.observed_at
        ):
            row["clock_note"] = "The reported receipt precedes the observation."


def attach_clock_details(case, rows):
    """Hydrate only visible source clocks, independently of acquisition rows."""
    by_kind = {}
    for row in rows:
        kind = row["kind"]
        row["clock_fields"] = [("Source offset and precision", "Not retained")]
        if row["event_label"] == "Collected":
            row["clock_label"] = "Collected"
            continue
        if kind in CALL_KINDS:
            row["clock_label"] = "Reported call start"
        elif kind == "text-message":
            row["clock_label"] = "Reported message time"
        else:
            row["clock_label"] = "Reported observation"
        by_kind.setdefault(kind, {})[row["id"]] = row
    _message_clocks(case, by_kind.get("text-message", {}))
    _vehicle_clocks(case, by_kind.get("vehicle-location", {}))
    for kind in CALL_KINDS:
        calls = by_kind.get(kind, {})
        for call in (
            scoped_evidence(case, kind)
            .filter(pk__in=calls)
            .select_related("import_row__batch")
            .only(
                "duration",
                "import_row__number",
                "import_row__raw",
                "import_row__batch__document_id",
                "import_row__batch__timezone",
                "import_row__batch__parser_version",
            )
        ):
            row = calls[call.pk]
            set_call_interval(row, row["event_at"], call.duration)
            if call.import_row_id:
                source = call.import_row
                row["clock_fields"] = [("Call date as supplied", source.raw["Date"])]
                _export(
                    row,
                    case,
                    source.batch.document_id,
                    source.number,
                    source.batch.timezone,
                    source.batch.parser_version,
                )
