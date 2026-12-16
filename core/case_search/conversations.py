"""Bounded conversational uploads. Citations always resolve to a single message."""

import json
from dataclasses import dataclass
from datetime import UTC, timedelta

from django.db.models import F, Q
from django.db.models.functions import Greatest, Least

from core.evidence.source_clocks import message_event_time
from core.evidence_chat import corpus
from core.models import HostedSearchItem, HostedSearchSource
from phone.models import TextMessageEvidence

# Export row numbers keep edits local. Short clock buckets bound the corresponding
# work for manually retained messages, which have no stable row number.
MAX_MESSAGES = 16
MAX_CHARS = 12_000
BREAK = timedelta(minutes=30)
MESSAGE = ("original", "text-message")


@dataclass
class Exchange:
    text: str
    locator: dict
    spans: list

    def matches(self, chunk):
        """Map exact provider substrings to real text, never synthetic headers."""
        if not chunk or len(chunk) > len(self.text):
            return
        matches = {}
        offset = self.text.find(chunk)
        while offset >= 0:
            for first, last, member, base in self.spans:
                key = member.locator["key"]
                if first >= offset + len(chunk) or last <= offset or key in matches:
                    continue
                begin = max(first, offset)
                end = min(last, offset + len(chunk))
                quote = self.text[begin:end]
                if quote.strip():
                    matches[key] = member, base + begin - first, quote
            offset = self.text.find(chunk, offset + 1)
        # Body ranges come first in dialogue order. A chunk can continue into
        # metadata for earlier messages, which still belong at their own turn.
        for _, _, member, _ in self.spans:
            if match := matches.pop(member.locator["key"], None):
                yield match


def _messages(case, through):
    return (
        corpus.rows(case, *MESSAGE, False, through)
        .defer(None)
        .filter(screenshot_context__isnull=True)
        .filter(
            Q(communication_context__isnull=True)
            | Q(
                communication_context__case=case,
                communication_context__message_id=F("pk"),
                communication_context__source_document__case=case,
                communication_context__source_document__is_archived=False,
                communication_context__source_sha256=F(
                    "communication_context__source_document__sha256"
                ),
            )
        )
    )


def _manual_bucket(rows, sender, recipient, at):
    clock = at.astimezone(UTC)
    lower = clock.replace(minute=clock.minute // 30 * 30, second=0, microsecond=0)
    return (
        rows.alias(
            first=Least("sender_id", "recipient_id"),
            second=Greatest("sender_id", "recipient_id"),
        )
        .filter(
            first=min(sender, recipient),
            second=max(sender, recipient),
            recipient__isnull=False,
            is_archived=False,
            communication_context__isnull=True,
            screenshot_context__isnull=True,
            occurred_at__gte=lower,
            occurred_at__lt=lower + BREAK,
        )
        .order_by("occurred_at", "pk")
    ), lower


def manual_change(index, anchor):
    """Revisit siblings when crossing a density boundary changes their partition.

    A seventeenth message can split a half-hour into smaller buckets even if
    the new message is alone in its own bucket. Export rows have fixed slots.
    """
    if not anchor.occurred_at or not anchor.recipient_id:
        return False
    rows = TextMessageEvidence.objects.filter(case_id=index.case_key)
    bucket, _ = _manual_bucket(
        rows, anchor.sender_id, anchor.recipient_id, anchor.occurred_at
    )
    # Only a split or merge needs work beyond the normal group refresh. A
    # removal may already have happened, leaving exactly sixteen neighbors.
    if not bucket[MAX_MESSAGES - 1 : MAX_MESSAGES].exists():
        return False
    return (
        _sources(index.pk)
        .filter(source_key__in=bucket.exclude(pk=anchor.pk).order_by().values("pk"))
        .update(dirty=True, offset=0, group_leader=None)
    )


def _peer_query(rows, anchor):
    sender, recipient = anchor.sender_id, anchor.recipient_id
    context = getattr(anchor, "communication_context", None)
    if context and recipient:
        rows = rows.filter(
            Q(sender_id=sender, recipient_id=recipient)
            | Q(sender_id=recipient, recipient_id=sender)
        )
    elif context:
        rows = rows.filter(group_source_id=anchor.group_source_id, recipient_id=None)
    if context:
        base = (context.source_row - 1) // MAX_MESSAGES * MAX_MESSAGES
        return rows.filter(
            communication_context__source_document_id=context.source_document_id,
            communication_context__native_thread_id=context.native_thread_id,
            communication_context__source_row__gt=base,
            communication_context__source_row__lte=base + MAX_MESSAGES,
        ).order_by("communication_context__source_row")
    if not anchor.occurred_at or not recipient:
        return rows.none()
    clock = anchor.occurred_at
    rows, lower = _manual_bucket(rows, sender, recipient, clock)
    # Subdivide dense periods, retaining the same boundary for every member.
    for seconds in (1800, 300, 60, 10, 1):
        start = lower + timedelta(
            seconds=int((clock - lower).total_seconds()) // seconds * seconds
        )
        subset = rows.filter(
            occurred_at__gte=start, occurred_at__lt=start + timedelta(seconds=seconds)
        )
        if not subset[MAX_MESSAGES : MAX_MESSAGES + 1].exists():
            return subset
    return rows.none()


def _peers(rows, anchor):
    # Resolve the bounded neighborhood once. Embedding its eligibility joins
    # inside the receipt lookup can produce a nested scan of the entire case.
    return list(corpus.clipped(_peer_query(rows, anchor), "body", 0, corpus.MAX_WINDOW))


def _groups(case, rows, through):
    group, size = [], 0
    previous = None
    for row in rows:
        stamp = message_event_time(row)
        context = getattr(row, "communication_context", None)
        label = stamp.isoformat() if stamp else context.raw_timestamp if context else ""
        header = f"[{label}] {row.sender}\n"
        found = corpus.material(
            case,
            *MESSAGE,
            row,
            False,
            0,
            corpus.MAX_WINDOW,
            through=through,
            literal=True,
            hosted_metadata=True,
        )
        length = len(header) + len(found.text) + 4 if found else 0
        if (
            not found
            or not row.body_length
            or len(found.text) != found.locator["length"]
            or length > MAX_CHARS
        ):
            if group:
                yield group
            group, size, previous = [], 0, None
            continue
        clock = stamp or row.occurred_at
        if group and (
            size + length > MAX_CHARS
            or len(group) == MAX_MESSAGES
            or (previous and clock and abs(clock - previous) > BREAK)
        ):
            yield group
            group, size = [], 0
        group.append((row, found, header))
        previous = clock
        size += length
    if group:
        yield group


def _render(group, allowed=None):
    # Place the dialogue first so adjacent speakers stay close even when the
    # searchable export metadata is long. The range map stays in Pandect.
    text, spans, dates, versions = "", [], [], []
    for row, found, header in group:
        text += header
        if allowed is None or row.pk in allowed:
            spans.append((len(text), len(text) + row.body_length, found, 0))
        text += found.text[: row.body_length] + "\n\n"
        dates.append(message_event_time(row) or row.collected_at or row.created_at)
        versions.append((str(row.pk), found.locator["version"]))
    for row, found, _ in group:
        base = found.locator["metadata_start"]
        details = found.text[base:]
        if allowed is None or row.pk in allowed:
            spans.append((len(text), len(text) + len(details), found, base))
        text += details + "\n\n"
    return Exchange(
        text,
        {
            "version": corpus.digest(json.dumps([versions, corpus.digest(text)])),
            "length": len(text),
            "kind": MESSAGE[1],
            "dates": (min(dates), max(dates)),
        },
        spans,
    )


def _sources(index_id):
    return HostedSearchSource.objects.filter(
        index_id=index_id, surface=MESSAGE[0], kind=MESSAGE[1]
    )


def disband(index_id, affected, *, withdraw):
    """Invalidate all contributing messages when any one is no longer eligible."""
    members = _sources(index_id)
    leaders = set()
    for pk, leader in affected.values_list("pk", "group_leader_id"):
        leaders.add(leader or pk)
    if not leaders:
        return False
    peers = members.filter(group_leader_id__in=leaders)
    shared = set(peers.values_list("group_leader_id", flat=True))
    if not shared:
        return False
    members.filter(Q(pk__in=shared) | Q(group_leader_id__in=shared)).update(
        dirty=True, offset=0, group_leader=None
    )
    if withdraw:
        HostedSearchItem.objects.filter(
            source_id__in=shared, source__index_id=index_id
        ).update(status="delete")
    return True


def prepare(case, source):
    """Choose a stable exchange under the index lock, or leave the source standalone."""
    rows = _messages(case, None)
    anchor = rows.filter(pk=source.source_key).defer("body").first()
    if not anchor:
        return source, None
    peers = _peers(rows, anchor)
    batches = list(_groups(case, peers, None))
    group = next(
        (batch for batch in batches if any(row.pk == anchor.pk for row, _, _ in batch)),
        [],
    )
    # A new long message can divide an existing exchange without belonging to
    # either half. Requeue only the groups whose old member links now cross a break.
    desired = {row.pk: batch[0][0].pk for batch in batches for row, _, _ in batch[1:]}
    indexed = _sources(source.index_id)
    peer_ids = list(
        indexed.filter(source_key__in=[peer.pk for peer in peers]).values_list(
            "pk", flat=True
        )
    )
    edges = indexed.filter(
        Q(pk__in=peer_ids) | Q(group_leader_id__in=peer_ids),
        group_leader__isnull=False,
    ).values_list("pk", "source_key", "group_leader__source_key")
    displaced = [pk for pk, key, leader in edges if desired.get(key) != leader]
    if displaced:
        disband(source.index_id, indexed.filter(pk__in=displaced), withdraw=False)
        source.group_leader_id = None
    if len(group) < 2:
        return source, None
    keys = [row.pk for row, _, _ in group]
    HostedSearchSource.objects.bulk_create(
        [
            HostedSearchSource(
                index_id=source.index_id,
                surface=MESSAGE[0],
                kind=MESSAGE[1],
                source_key=key,
            )
            for key in keys
            if key != source.source_key
        ],
        ignore_conflicts=True,
    )
    members = _sources(source.index_id).filter(source_key__in=keys)
    # An insertion can split one earlier exchange. Its displaced members must
    # also be processed, but unchanged groups keep their passage identities.
    disband(source.index_id, members, withdraw=False)
    leader = (
        source
        if keys[0] == source.source_key
        else members.select_related("index").get(source_key=keys[0])
    )
    peers = members.exclude(pk=leader.pk)
    HostedSearchItem.objects.filter(source__in=peers).exclude(status="delete").update(
        status="delete"
    )
    peers.update(
        group_leader=leader, dirty=False, offset=0, unavailable_since_indexing=False
    )
    leader.group_leader_id = None
    leader.offset = 0
    if source.pk != leader.pk:
        source.group_leader_id = leader.pk
        source.dirty = False
    return leader, _render(group)


def read(case, source, members, through, filters, chat_scope):
    """Reconstruct all ordered ranges from retained membership and current versions."""
    from core.evidence_chat.search_scope import scope_rows

    from . import material

    keys = [source.source_key, *members]
    rows = _messages(case, through)
    anchor = rows.filter(pk=source.source_key).defer("body").first()
    if not anchor or len(keys) > MAX_MESSAGES:
        return None
    # A neighboring deletion can merge clock buckets. An unchanged group
    # remains valid if its original members are still consecutive. Never
    # bridge an intervening message or reassign a quote to a new neighbor.
    peers = _peers(rows, anchor)
    start = next(
        (i for i, row in enumerate(peers) if row.pk == source.source_key), None
    )
    if start is None:
        return None
    selected = peers[start : start + len(keys)]
    if {row.pk for row in selected} != set(keys):
        return None
    group = next(_groups(case, selected, through), [])
    if len(group) != len(keys):
        return None
    allowed = None
    if filters:
        rows = rows.filter(pk__in=keys)
        if filters.get("record_type") and filters["record_type"] != MESSAGE[1]:
            return None
        if chat_scope:
            rows = scope_rows(rows, case, *MESSAGE, filters)
        else:
            rows = rows.alias(
                search_date=material.message_search_date(case, through=through)
            )
            if start := filters.get("start"):
                rows = rows.filter(search_date__gte=start)
            if end := filters.get("end"):
                rows = rows.filter(search_date__lt=end)
        allowed = set(rows.values_list("pk", flat=True))
    return _render(group, allowed)
