"""Browse distinct case originals by saved identities, dates and explicit links."""

import json
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import islice
from uuid import uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Count, DateField, F, Q, Value, Window
from django.db.models.functions import (
    Coalesce,
    Collate,
    Greatest,
    Least,
    Left,
    RowNumber,
    TruncDate,
)
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from cases.permissions import case_context, get_case_for_verified_user
from core.analysis import graph_live
from core.analysis.errors import AnalysisError
from core.evidence.citation_navigation import citation_navigation_context
from core.evidence.queries import (
    active_at_cutoff,
    local_date_range,
    scoped_evidence,
    text_sha256,
)
from core.evidence.source_clocks import attach_daily_message_clocks
from core.evidence.types import CALL_KINDS, KIND_LABELS, KINDS, LOCATION_KINDS
from core.evidence_chat.search_budget import timed_query
from core.usage_budget import reserve_request
from geo.models import PointOfInterest, active_mitrail_gps_links
from people.choices import record_labels
from people.models import Person
from phone.analysis.deterministic.imessage import MAX_FIELD_CHARS
from phone.conversations import conversation_url, pair_messages
from phone.grouped_transcript import GroupedTranscript
from phone.instagram_navigation import (
    instagram_contexts,
    instagram_source_url,
    instagram_thread_url,
)
from phone.instagram_parser import PARSER_VERSION as INSTAGRAM
from phone.models import (
    CommunicationContext,
    MessageImageAttachment,
    ScreenshotMessageSource,
)
from phone.recorded_messages import export_session_name
from phone.transcript import transcript_messages
from text.analysis.written_communication import eligible_writing_attributions
from vehicle.models import Vehicle

PAGE_SIZE = 25
MAX_GRAPH_ITEMS = 10_000
MAX_GROUP_KEY_BYTES = 4 * 1024 * 1024
SECTIONS = {
    "conversations": "Conversations",
    "vehicles": "Vehicles",
    "people": "People",
    "places": "Places",
    "unlinked": "Unlinked",
}
MESSAGE = "text-message"
VEHICLE = "vehicle-location"


@dataclass
class Group:
    key: str
    title: str
    label: str
    total: int
    cited: int
    url: str = ""
    pair: tuple = ()
    export: tuple = ()


def _bounded(items):
    """Keep only bounded summaries in the web process. Never publish a prefix."""
    # Close server-side cursors before rolling back the timed transaction.
    with closing(items):
        rows = list(islice(items, MAX_GRAPH_ITEMS + 1))
    if len(rows) > MAX_GRAPH_ITEMS:
        raise AnalysisError("graph_budget_exhausted")
    return rows


def _person_labels(case):
    people = Person.objects.filter(case=case).only(
        "first_name", "last_name", "email", "phone_number"
    )
    return record_labels(_bounded(people.iterator()))


def _counts(rows, cited):
    return rows.annotate(total=Count("pk"), cited=Count("pk", filter=Q(pk__in=cited)))


def _message_contexts(case, message_ids):
    return CommunicationContext.objects.filter(
        case=case,
        message_id__in=message_ids,
        source_document__case=case,
        source_document__is_archived=False,
        source_sha256=F("source_document__sha256"),
    )


def _export_threads(case, messages):
    # Group exports retain their source identity. A direct message can also
    # have a supplied native thread ID. Instagram uses its saved thread instead.
    return (
        _message_contexts(case, messages)
        .exclude(
            source_document__instagram_source__thread__case=case,
            parser_version=INSTAGRAM,
        )
        .filter(
            Q(message__group_source_id=F("source_document_id"))
            | ~Q(native_thread_id="")
        )
        .annotate(session=export_session_name("source_context"))
        .order_by()
    )


def _conversations(case, messages, cited, selected):
    people = _person_labels(case)
    direct = (
        messages.filter(recipient_id__isnull=False)
        .order_by()
        .values(
            first=Least("sender_id", "recipient_id"),
            second=Greatest("sender_id", "recipient_id"),
        )
    )
    for row in _counts(direct, cited).iterator():
        a, b = row["first"], row["second"]
        yield Group(
            f"pair:{a}:{b}",
            f"{people[str(a)]} ↔ {people[str(b)]}",
            f"Person pair · {str(a)[:8]} · {str(b)[:8]}",
            row["total"],
            row["cited"],
            reverse("phone:conversation_detail", args=[case.pk, a, b]),
            (a, b),
        )
    # One Instagram thread can span several retained JSON documents. A direct
    # message can also appear in its person pair without becoming a new original.
    instagram = (
        instagram_contexts(case)
        .filter(message__in=messages, source_document__is_archived=False)
        .order_by()
    )
    threads = instagram.values(
        thread=F("source_document__instagram_source__thread_id"),
        title=F("source_document__instagram_source__thread__title"),
    ).annotate(
        total=Count("message_id", distinct=True),
        cited=Count("message_id", filter=Q(message_id__in=cited), distinct=True),
    )
    for row in threads.iterator():
        thread = row["thread"]
        yield Group(
            f"instagram:{thread}",
            row["title"],
            f"Instagram thread · {str(thread)[:8]}",
            row["total"],
            row["cited"],
            instagram_thread_url(case, thread),
        )
    groups = (
        _export_threads(case, messages)
        .values(
            "source_document_id",
            "source_document__title",
            # Compare exact keys without a locale sort of long Unicode names.
            # Fetch one extra character so oversized values fail instead of merging.
            session=Collate(Left("session", MAX_FIELD_CHARS + 1), "C"),
            thread=Collate("native_thread_id", "C"),
        )
        .annotate(
            total=Count("message_id"),
            cited=Count("message_id", filter=Q(message_id__in=cited)),
        )
    )
    # Charge each distinct export key before JSON escaping and hashing.
    remaining = MAX_GROUP_KEY_BYTES
    for row in groups.iterator(chunk_size=8):
        pk = row["source_document_id"]
        session, thread = row["session"], row["thread"]
        remaining -= len(session.encode()) + len(thread.encode())
        if remaining < 0 or len(session) > MAX_FIELD_CHARS:
            raise AnalysisError("graph_budget_exhausted")
        # Keep source-supplied names out of URLs and logs.
        identifier = uuid5(pk, json.dumps([session, thread]))
        key = f"group:{identifier}"
        label = "Native thread" if thread else "Group export"
        title = session or row["source_document__title"]
        yield Group(
            key,
            title[:254] + "…" if len(title) > 255 else title,
            f"{label} · {str(identifier)[:8]}",
            row["total"],
            row["cited"],
            reverse("core:evidence:detail", args=[case.pk, "document", pk]),
            export=(pk, session, thread) if key == selected else (),
        )


def _vehicles(case, rows, cited):
    vehicles = record_labels(
        _bounded(Vehicle.objects.filter(case=case).defer("notes").iterator())
    )
    counts = {
        str(row["vehicle_id"]): (row["total"], row["cited"])
        for row in _counts(rows.order_by().values("vehicle_id"), cited).iterator()
    }
    for key, title in vehicles.items():
        total, linked = counts.get(key, (0, 0))
        yield Group(
            key,
            title,
            f"Vehicle · {key[:8]}",
            total,
            linked,
            reverse("vehicle:detail", args=[case.pk, key]),
        )


def _writing_links(case):
    return eligible_writing_attributions(case).filter(
        Q(text_evidence__isnull=False, source_sha256=F("text_evidence__sha256"))
        | Q(passage__isnull=False, source_sha256=text_sha256("passage__text"))
    )


def _people(case, active, cited):
    # Count saved roles in SQL. A self-addressed record counts only once.
    people = _person_labels(case)
    counts = defaultdict(lambda: [0, 0])
    for kind in (MESSAGE, *CALL_KINDS, "person-location"):
        fields = (
            ("person_id",)
            if kind == "person-location"
            else ("sender_id", "recipient_id")
        )
        for field in fields:
            rows = active[kind].exclude(**{field: None})
            if field == "recipient_id":
                rows = rows.exclude(recipient_id=F("sender_id"))
            for row in _counts(rows.order_by().values(field), cited[kind]).iterator():
                key = str(row[field])
                counts[key][0] += row["total"]
                counts[key][1] += row["cited"]
    attributed = set()
    original = Coalesce("text_evidence_id", "passage__evidence_id")
    linked = Q(text_evidence_id__in=cited["text"])
    for kind in ("document", "image"):
        linked |= Q(passage__kind=kind, passage__evidence_id__in=cited[kind])
    writing = (
        _writing_links(case)
        .order_by()
        .values("person_id", "passage__kind")
        .annotate(
            total=Count(original, distinct=True),
            cited=Count(original, filter=linked, distinct=True),
        )
    )
    for row in writing.iterator():
        key = str(row["person_id"])
        attributed.add(key)
        counts[key][0] += row["total"]
        counts[key][1] += row["cited"]
    for pk, title in people.items():
        total, linked = counts[pk]
        label = " · Investigator attribution" if pk in attributed else ""
        yield Group(
            pk,
            title,
            f"Person · {pk[:8]}{label}",
            total,
            linked,
            reverse("people:detail", args=[case.pk, pk]),
        )


def _unlinked(case, active, cited):
    messages = active[MESSAGE]
    contexts = _message_contexts(case, messages)
    attachments = MessageImageAttachment.objects.filter(context__in=contexts)
    writing = _writing_links(case)
    for kind in ("text", "image", "audio", "document", *CALL_KINDS):
        rows = active[kind].exclude(pk__in=cited[kind])
        if kind == "text":
            rows = rows.exclude(
                pk__in=writing.exclude(text_evidence_id=None).values("text_evidence_id")
            )
        elif kind in ("document", "image"):
            rows = rows.exclude(
                pk__in=writing.filter(passage__kind=kind).values("passage__evidence_id")
            )
        if kind in CALL_KINDS:
            rows = rows.filter(sender_id=None, recipient_id=None)
        elif kind != "text":
            rows = rows.exclude(
                pk__in=attachments.filter(**{kind + "__isnull": False}).values(kind)
            )
            if kind == "image":
                shots = ScreenshotMessageSource.objects.filter(
                    case=case,
                    message__in=messages,
                    image__case=case,
                    source_sha256=F("image__sha256"),
                )
                rows = rows.exclude(pk__in=shots.values("image_id"))
            elif kind == "audio":
                rows = rows.exclude(
                    pk__in=messages.exclude(voice_note_id=None).values("voice_note_id")
                )
            else:
                rows = rows.exclude(pk__in=contexts.values("source_document_id"))
                for call in CALL_KINDS:
                    rows = rows.exclude(
                        pk__in=active[call]
                        .exclude(import_row_id=None)
                        .values("import_row__batch__document_id")
                    )
                rows = rows.exclude(
                    pk__in=active[VEHICLE]
                    .exclude(import_batch_id=None)
                    .values("import_batch__document_id")
                ).exclude(pk__in=active_mitrail_gps_links(case).values("document_id"))
        yield kind, rows


def activity_groups(case, section, active, cited, selected):
    """Use the same bounded identities for graph drill-downs and the calendar."""
    if section == "conversations":
        return _bounded(_conversations(case, active[MESSAGE], cited[MESSAGE], selected))
    return _bounded(_vehicles(case, active[VEHICLE], cited[VEHICLE]))


def activity_timeline(case, group, active):
    if group.pair:
        rows = active_at_cutoff(pair_messages(case, *group.pair), MESSAGE, None)
        targets = GroupedTranscript(case, rows).grouped_originals(limit=MAX_GRAPH_ITEMS)
        if targets is None:
            raise AnalysisError("graph_budget_exhausted")
    elif group.key.startswith("instagram:"):
        contexts = instagram_contexts(case).filter(
            source_document__instagram_source__thread_id=group.key.split(":")[1],
            source_document__is_archived=False,
        )
        rows = active[MESSAGE].filter(pk__in=contexts.values("message_id"))
        targets = {}
    elif group.export:
        document, session, thread = group.export
        contexts = _export_threads(case, active[MESSAGE]).filter(
            source_document_id=document, session=session, native_thread_id=thread
        )
        rows = active[MESSAGE].filter(pk__in=contexts.values("message_id"))
        targets = {}
    else:
        rows = (
            active[VEHICLE]
            .filter(vehicle_id=group.key)
            .annotate(
                transcript_day=TruncDate("observed_at"),
            )
            .order_by(F("observed_at").asc(nulls_last=True), "pk")
        )
        return VEHICLE, rows, {}
    return MESSAGE, transcript_messages(rows, case), targets


def activity_window(rows, kind, start, end):
    """Use the Daily timeline's UTC bounds even for timezone aliases such as CET."""
    if kind == MESSAGE:
        stamp = "transcript_at"
        rows = rows.annotate(transcript_day=F("transcript_date"))
    else:
        stamp = "observed_at"
        rows = rows.annotate(transcript_day=Value(None, output_field=DateField()))
    if start is None:
        return rows.filter(transcript_day=None, **{stamp: None})
    return rows.filter(
        Q(transcript_day__range=(start, end))
        | local_date_range(stamp, start=start, end=end)
    )


def _calendar(rows, targets, cited, selected, page_no, *, calendar_kind=None):
    """Aggregate dates in PostgreSQL. Inspect only grouped members locally."""
    days = _counts(rows.order_by().values("transcript_day"), cited).order_by(
        F("transcript_day").asc(nulls_last=True)
    )
    result = {}
    if selected:
        try:
            day = None if selected == "unknown" else date.fromisoformat(selected)
        except ValueError:
            raise Http404 from None
        if day and day.isoformat() != selected:
            raise Http404
        if calendar_kind:
            rows = activity_window(rows, calendar_kind, day, day).annotate(
                transcript_day=Value(day, output_field=DateField())
            )
            entry = rows.aggregate(
                total=Count("pk"), cited=Count("pk", filter=Q(pk__in=cited))
            )
            entry["transcript_day"] = day
        else:
            entry = days.filter(transcript_day=day).first()
            earlier = (
                days.filter(transcript_day__lt=day)
                if day
                else days.exclude(transcript_day=None)
            )
            result["date_page"] = earlier.count() // PAGE_SIZE + 1
            rows = rows.filter(transcript_day=day)
        if not entry or not entry["total"]:
            raise Http404
        result["day"] = entry
        visible = [entry]
    else:
        page = Paginator(days, PAGE_SIZE).get_page(page_no)
        visible = page
        result["days"] = page

    # A confirmed match may span two dates. It contributes one display row
    # to each date, while the whole conversation counts it just once.
    by_day = {}
    for entry in visible:
        day = entry["day"] = entry.pop("transcript_day")
        entry["key"] = day.isoformat() if day else "unknown"
        entry["messages"] = entry["total"]
        by_day[day] = entry
    if targets:
        seen = set()
        members = rows.filter(pk__in=targets).order_by()
        for pk, day in members.values_list("pk", "transcript_day").iterator():
            if day in by_day:
                key = (day, targets[pk])
                if key in seen:
                    by_day[day]["messages"] -= 1
                seen.add(key)
    return result, rows


def _exports(case, records):
    entries = (
        _message_contexts(case, records)
        .select_related("source_document__instagram_source__thread")
        .only(
            "message_id",
            "source_document_id",
            "source_row",
            "parser_version",
            "source_document__title",
            "source_document__instagram_source__thread__case_id",
        )
        .annotate(
            ordinal=Window(
                RowNumber(),
                partition_by="message_id",
                order_by=["source_document_id", "source_row"],
            ),
        )
        .filter(ordinal__lte=4)
        .order_by("message_id", "ordinal")
    )
    for entry in entries:
        item = records[entry.message_id]
        if entry.ordinal == 4:
            item["more_exports"] = item["url"] + "?info=1#imported-source-context"
            continue
        document = entry.source_document
        source = getattr(document, "instagram_source", None)
        if (
            entry.parser_version == INSTAGRAM
            and source
            and source.thread.case_id == case.pk
        ):
            url = instagram_source_url(case, source, entry.source_row)
        else:
            url = reverse(
                "core:evidence:detail", args=[case.pk, "document", document.pk]
            )
        item["exports"].append((document.title, entry.source_row, url))


def _originals(case, kind, rows, citations, targets):
    records = {}
    for row in rows:
        key = row.pk
        item = {
            "id": row.pk,
            "label": KIND_LABELS[kind],
            "title": row.title,
            "url": reverse("core:evidence:detail", args=[case.pk, kind, row.pk]),
            "exports": [],
            "display": targets.get(row.pk, row.pk),
        }
        if key in citations:
            item["address_estimate"] = citations[key]["estimate"]
            item["suggestion"] = citations[key]["suggestion"]
            item["relationship"] = citations[key]["relationship"]
            item["citation"] = reverse(
                "core:analysis:graph",
                args=[case.pk],
                query=citations[key]["route"],
                fragment="citation",
            )
        if kind == MESSAGE:
            item["kind"] = "message"
            item["when"] = row.transcript_at
            item["estimated"] = row.estimated_at or row.estimated_date
            item["day_only"] = row.transcript_day and not row.transcript_at
            if row.recipient_id:
                item["conversation"] = conversation_url(case, row)
        if kind in LOCATION_KINDS:
            item["when"] = row.observed_at
            item["coordinates"] = (
                (row.latitude, row.longitude) if row.latitude is not None else None
            )
            item["address"] = row.address
            if kind == VEHICLE and row.import_batch_id:
                item["source_row"] = row.source_row
                item["import_url"] = reverse(
                    "geo:vehicle_import_review",
                    args=[case.pk, row.import_batch_id],
                    query={"source_row": row.source_row},
                )
        records[row.pk] = item
    if kind == MESSAGE:
        attach_daily_message_clocks(case, records.values())
        _exports(case, records)
    elif kind == VEHICLE:
        for link in active_mitrail_gps_links(case).filter(observation_id__in=records):
            item = records[link.observation_id]
            item["gps"] = link
            item["gps_url"] = reverse(
                "core:evidence:detail", args=[case.pk, "document", link.document_id]
            )
    return records


def bounded_graph(
    request, case, render_page, *, error_template="core/analysis/graph_groups.html"
):
    if request.method == "HEAD":
        return HttpResponse()

    # Preserve the local day on links from the calendar across device zones.
    zone = timezone.get_current_timezone()
    if "zone" in request.GET and (
        request.GET.get("view") == "calendar" or request.GET.get("day")
    ):
        name = request.GET["zone"]
        if len(name) > 100:
            raise Http404
        try:
            zone = ZoneInfo(name)
        except ZoneInfoNotFoundError, ValueError:
            raise Http404 from None

    # Charge all grouping views together, even when the query
    # times out and its transaction rolls back. Never cache evidence or counts.
    cooldown = f"graph-groups:{case.pk}:{request.user.pk}"
    limited = cache.get(cooldown) or not reserve_request(
        "graph-groups",
        request.user.pk,
        case.pk,
        installation_limit=144,
        account_limit=36,
        case_limit=72,
        window=timedelta(minutes=1),
    )
    if not limited:
        try:
            with (
                timezone.override(zone),
                timed_query(error_code="graph_budget_exhausted"),
            ):
                return render_page(request, case)
        except AnalysisError as error:
            if error.code != "graph_budget_exhausted":
                raise
            cache.set(cooldown, True, timeout=60)

    # The timed transaction may have expired while access was changing.
    case = get_case_for_verified_user(request.user.pk, case.pk)
    calendar = request.GET.get("view", "shared") == "calendar"
    response = render(
        request,
        "core/evidence/activity_calendar.html" if calendar else error_template,
        case_context(case, request.user)
        | {
            "nav_section": "chronology" if calendar else "connections",
            "view": request.GET.get("view", "shared"),
            "unavailable": True,
            "limited": limited,
        },
        status=429 if limited else 503,
    )
    response["Retry-After"] = "60"
    return response


def group_page(request, case, *, section, get_citations):
    show_leads = request.GET.get("leads") == "1"
    cited = get_citations(case, show_leads=show_leads)
    key = request.GET.get("group", "")
    selected = request.GET.get("day", "")
    active = {
        kind: active_at_cutoff(scoped_evidence(case, kind), kind, None)
        for kind in KINDS
    }
    counts = {kind: rows.count() for kind, rows in active.items()}
    context = case_context(case, request.user) | {
        "nav_section": "connections",
        "view": request.GET["view"],
        "section": section,
        "sections": SECTIONS,
        "original_count": sum(counts.values()),
        "cited_count": sum(map(len, cited.values())),
        "zone": timezone.get_current_timezone_name(),
    }
    if section in ("conversations", "vehicles"):
        groups = activity_groups(case, section, active, cited, key)
    elif section == "people":
        groups = _bounded(_people(case, active, cited))
    else:
        if section == "places":
            queries = {kind: active[kind] for kind in LOCATION_KINDS}
            queries["poi"] = PointOfInterest.objects.filter(
                person__case=case
            ).select_related("person")
        else:
            queries = dict(_unlinked(case, active, cited))
        groups = []
        for kind, rows in queries.items():
            total = counts[kind] if kind in LOCATION_KINDS else rows.count()
            if total:
                label = KIND_LABELS.get(kind, "Person points of interest")
                basis = (
                    "Investigator assertions"
                    if kind == "poi"
                    else "Reported observations"
                    if section == "places"
                    else "No visible links"
                )
                groups.append(
                    Group(
                        kind,
                        label,
                        basis,
                        total,
                        len(cited[kind]) if section == "places" else 0,
                    )
                )
    groups.sort(key=lambda row: (-row.total, row.title.casefold(), row.key))
    page_no = request.GET.get("page")
    if not key:
        context["groups"] = Paginator(groups, PAGE_SIZE).get_page(page_no)
    else:
        group = next((g for g in groups if g.key == key), None)
        if group is None or section == "people":
            raise Http404
        context["group"] = group
        context["group_page"] = groups.index(group) // PAGE_SIZE + 1
        if section in ("conversations", "vehicles"):
            context.update(citation_navigation_context(request))
            kind, rows, targets = activity_timeline(case, group, active)
            context["message_group"] = kind == MESSAGE
            sizes = Counter(targets.values())
            context["message_count"] = group.total - len(targets) + len(sizes)
            summary, rows = _calendar(
                rows,
                targets,
                cited[kind],
                selected,
                page_no,
                calendar_kind=kind if "zone" in request.GET else None,
            )
            context.update(summary)
            if selected:
                if kind == MESSAGE:
                    rows = rows.defer("body")
                page_no = graph_live.record_page_number(
                    request, rows, PAGE_SIZE, timeline=kind
                )
                page = Paginator(rows, PAGE_SIZE).get_page(page_no)
                records = _originals(case, kind, page, cited[kind], targets)
                bundles = defaultdict(list)
                for row in records.values():
                    row["bundle_size"] = sizes[row["display"]]
                    bundles[row["display"]].append(row)
                page.object_list = [
                    row for bundle in bundles.values() for row in bundle
                ]
                context["records"] = page
        else:
            rows = queries[key].order_by("pk")
            page_no = graph_live.record_page_number(request, rows, PAGE_SIZE)
            if key == "poi":
                context["pois"] = Paginator(rows, PAGE_SIZE).get_page(page_no)
            else:
                if key == "text":
                    rows = rows.defer("body")
                page = Paginator(rows, PAGE_SIZE).get_page(page_no)
                page.object_list = list(
                    _originals(case, key, page, cited[key], {}).values()
                )
                context["records"] = page
    if "records" in context:
        page = context["records"]
        origin = reverse(
            "core:analysis:graph",
            args=[case.pk],
            query={
                **({"leads": "1"} if show_leads else {}),
                "view": context["view"],
                "section": section,
                "group": key,
                "page": page.number,
            }
            | ({"day": selected} if "day" in context else {})
            | ({"zone": context["zone"]} if "zone" in request.GET else {})
            | (
                {"source_return": request.GET["source_return"]}
                if context.get("citation_back_url")
                else {}
            ),
        )
        for row in page:
            row["origin"] = f"{origin}#record-{row['id']}"
    detail = context.get("records", context.get("pois"))
    return render(
        graph_live.at_page(request, detail), "core/analysis/graph_groups.html", context
    )
