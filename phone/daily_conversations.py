"""Calendar days and saved AI reports for the direct-message transcript."""

from collections import Counter
from datetime import date, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from django.core.paginator import Paginator
from django.db.models import (
    CharField,
    Count,
    DateField,
    Exists,
    F,
    Func,
    Max,
    Min,
    OuterRef,
    Q,
    Sum,
    Value,
)
from django.db.models.functions import Length, TruncDate
from django.utils import timezone

from core.analysis.execution import case_grant_revision, selected_ai_executions
from core.analysis.presentation import participant_text
from core.evidence.source_clocks import (
    message_recorded_day,
    messages_on_recorded_day,
)
from phone.analysis.daily import (
    DAILY_ANALYSIS_VERSION,
    MAX_DAILY_CHARACTERS,
    daily_message_limit,
)
from phone.conversations import (
    imported_contexts,
    matching_copy_groups,
    pair_messages,
    reported_pair,
    timeline_messages,
)
from phone.grouping_models import ConversationPairRevision, DailyConversationReport
from phone.models import TextMessageEvidence

DAILY_OPERATION = "session_summaries"
DAILY_PAGE_SIZE = 30
DELIVERY_LEASE = timedelta(hours=2)
DELIVERING = (
    DailyConversationReport.Status.QUEUED,
    DailyConversationReport.Status.RUNNING,
)


def daily_route(case):
    if not case.daily_reports_enabled or not case.reporting_timezone:
        return None
    execution = selected_ai_executions(case, DAILY_OPERATION, {}).get("gateway")
    if execution and (grant := case_grant_revision(case, DAILY_OPERATION, execution)):
        return execution, grant
    return None


def daily_enabled(case):
    return daily_route(case) is not None


def daily_zone(case):
    return ZoneInfo(case.reporting_timezone or "UTC")


def daily_configuration(case):
    return f"{daily_zone(case).key}:{DAILY_ANALYSIS_VERSION}"


def daily_pair(case, first, second):
    first_id, second_id = sorted(
        (getattr(first, "pk", first), getattr(second, "pk", second))
    )
    return ConversationPairRevision.objects.filter(
        case=case, first_person_id=first_id, second_person_id=second_id
    )


def daily_timeline(case, first, second):
    contexts = imported_contexts(case, pair=(first, second))
    return timeline_messages(
        pair_messages(case, first, second), contexts, matching_copy_groups(contexts)
    )


def daily_messages(case, timeline, day):
    return messages_on_recorded_day(timeline, case, day, tzinfo=daily_zone(case))


def case_daily_reports(case):
    people = case.people.order_by().values("pk")
    return DailyConversationReport.objects.filter(
        case=case,
        pair__case=case,
        pair__first_person_id__in=people,
        pair__second_person_id__in=people,
    )


def daily_reports_for_deletion(case, message_ids):
    """Identify exact memberships and legacy over-limit reports that omitted IDs."""
    reports = DailyConversationReport.objects.all()
    message_ids = [str(pk) for pk in message_ids]
    exact = Q(source_ids__has_any_keys=message_ids)
    legacy = Q(source_ids=[], source_count__gt=0, status="insufficient")
    legacy &= Q(case=case) | Q(pair__case=case)
    # Legacy rows retain their reporting zone, pair and day. Only a message
    # present when the report was retained could have contributed to it.
    zone = Func(
        OuterRef("configuration"),
        Value(":"),
        Value(1),
        function="split_part",
        output_field=CharField(),
    )
    local_day = Func(
        Func(zone, F("occurred_at"), function="timezone"),
        function="date",
        output_field=DateField(),
    )
    first = OuterRef("pair__first_person_id")
    second = OuterRef("pair__second_person_id")
    candidates = (
        TextMessageEvidence.objects.filter(
            reported_pair(first, second),
            case=case,
            pk__in=message_ids,
            created_at__lte=OuterRef("updated_at"),
        )
        .alias(recorded=message_recorded_day(case, local_day))
        .filter(recorded=OuterRef("day"))
    )
    return reports.filter(exact | (legacy & Exists(candidates)))


def day_selection(messages):
    """Read immutable identities and lengths before accessing message bodies."""
    limit = daily_message_limit()
    rows = list(
        messages.annotate(characters=Length("body")).values_list(
            "pk", "sha256", "characters"
        )[: limit + 1]
    )
    if len(rows) > limit or sum(length for _, _, length in rows) > MAX_DAILY_CHARACTERS:
        return None
    digest = sha256(f"{len(rows)}\n".encode())
    for pk, checksum, _ in rows:
        digest.update(f"{pk}:{checksum}\n".encode())
    return digest.hexdigest(), [str(pk) for pk, _, _ in rows]


def _day_row(
    case,
    timeline,
    counts,
    characters,
    pair,
    report,
    day,
    first,
    second,
    enabled,
    previous,
):
    first_count, second_count = counts[day, first.pk], counts[day, second.pk]
    row = {"day": day, "first_count": first_count, "second_count": second_count}
    if not (first_count or second_count):
        return row | {"status": "empty"}
    if (
        first_count + second_count > daily_message_limit()
        or characters[day] > MAX_DAILY_CHARACTERS
    ):
        return row | {"status": "insufficient"}
    if not report:
        status = "updating" if previous else "pending"
        return row | {"status": status if enabled else "unavailable"}
    if pair.daily_revision != pair.revision or (
        not pair.daily_complete
        and (pair.daily_cursor is None or day > pair.daily_cursor)
    ):
        selection = day_selection(daily_messages(case, timeline, day))
        if not selection or selection[0] != report.digest:
            return row | {"status": "updating" if enabled else "unavailable"}
    status = report.status
    if status in DELIVERING and report.updated_at < timezone.now() - DELIVERY_LEASE:
        status = "failed"
    elif status in (*DELIVERING, "pending"):
        status = ("updating" if previous else "pending") if enabled else "unavailable"
    row["status"] = status
    if status in {"complete", "insufficient"}:
        sentiments = report.result.get("sentiments", {})
        row.update(
            summary=participant_text(
                report.result.get("summary", ""),
                {("sender", str(person.pk)): str(person) for person in (first, second)},
                operation=DAILY_OPERATION,
            ),
            first_sentiment=sentiments.get(str(first.pk), "").title(),
            second_sentiment=sentiments.get(str(second.pk), "").title(),
            citations=list(
                dict.fromkeys(a["source_id"] for a in report.result.get("anchors", []))
            ),
        )
    return row


def daily_overview(case, first, second, page, *, focus_day=None):
    enabled = daily_enabled(case)
    pair = daily_pair(case, first, second).first()
    timeline = daily_timeline(case, first, second)
    dated = timeline.order_by().annotate(
        day=message_recorded_day(
            case, TruncDate("occurred_at", tzinfo=daily_zone(case))
        )
    )
    bounds = dated.aggregate(
        first=Min("day"),
        last=Max("day"),
        undated=Count("pk", filter=Q(day__isnull=True)),
    )
    date_range = (
        range(bounds["first"].toordinal(), bounds["last"].toordinal() + 1)
        if bounds["first"]
        else range(0)
    )
    if focus_day and focus_day.toordinal() in date_range:
        page = (focus_day.toordinal() - date_range.start) // DAILY_PAGE_SIZE + 1
    page_obj = Paginator(date_range, DAILY_PAGE_SIZE).get_page(page)
    visible_days = [date.fromordinal(value) for value in page_obj.object_list]
    counts, characters = Counter(), Counter()
    for day, sender, count, size in (
        dated.filter(day__in=visible_days)
        .values("day", "sender_id")
        .annotate(count=Count("pk"), size=Sum(Length("body")))
        .values_list("day", "sender_id", "count", "size")
    ):
        counts[day, sender] = count
        characters[day] += size
    reports = (
        {
            row.day: row
            for row in DailyConversationReport.objects.filter(
                case=case,
                pair=pair,
                configuration=daily_configuration(case),
                current=True,
                day__in=visible_days,
            )
        }
        if pair
        else {}
    )
    previous = set(
        DailyConversationReport.objects.filter(
            case=case,
            pair=pair,
            current=False,
            status=DailyConversationReport.Status.COMPLETE,
            day__in=[
                day
                for day, report in reports.items()
                if report.status in (*DELIVERING, "pending")
            ],
        ).values_list("day", flat=True)
    )
    if (
        reports
        and not ConversationPairRevision.objects.filter(
            pk=pair.pk, case=case, revision=pair.revision
        ).exists()
    ):
        # The counts and saved reports came from separate reads during a write.
        previous.update(reports)
        reports.clear()
    page_obj.object_list = [
        _day_row(
            case,
            timeline,
            counts,
            characters,
            pair,
            reports.get(day),
            day,
            first,
            second,
            enabled,
            day in previous,
        )
        for day in visible_days
    ]
    return {
        "page_obj": page_obj,
        "undated_count": bounds["undated"],
        "reporting_timezone": daily_zone(case).key,
        "enabled": enabled,
    }
