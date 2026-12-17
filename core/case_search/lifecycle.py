"""Transactional delivery of private search instances and versioned passage windows."""

import json
import logging
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from itertools import batched
from math import ceil, floor
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4

from celery.signals import worker_ready
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from django.utils import timezone

from cases.external import external_services_allowed
from cases.models import Case, CaseActivity
from cases.permissions import get_case_for_verified_user
from core.models import (
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRecheck,
    HostedSearchRefresh,
    HostedSearchSource,
    ImportantNote,
)
from core.task_delivery import TaskDelivery, TaskStatus, task

from . import cloudflare, conversations, material
from .cloudflare import HostedSearchError
from .policy import active_case
from .receipt_keys import receipt_signature

CLAIM_GRACE = timedelta(minutes=5)
PREPARE_LIMIT = 16
PREPARE_SECONDS = 10
TRANSFER_LIMIT = 4
STATUS_LIMIT = 50
STATUS_FALLBACK_LIMIT = 2
POLL_INTERVAL = timedelta(seconds=30)
RETRY_DELAYS = (15, 60, 240)
ITEM_FAILURES = {"search_item_failed", "search_delete_failed"}
DELIVERY_ERRORS = (HostedSearchError, PermissionDenied, Http404)
logger = logging.getLogger("core.background.search")

# A new UI notice or provider message must not expand what we log.
LOGGABLE_ERRORS = {
    "search_cleanup_pending",
    "search_configuration",
    "search_deadline",
    "search_delete_failed",
    "search_disabled",
    "search_instance_private",
    "search_inventory_changed",
    "search_inventory_limit",
    "search_inventory_unmanaged",
    "search_item_failed",
    "search_preparing",
    "search_quota",
    "search_rate_limit",
    "search_refresh_timeout",
    "search_response_invalid",
    "search_storage_unavailable",
    "search_unavailable",
    "search_view_budget",
}


def activity_changed(index):
    case_id = index.case_key
    transaction.on_commit(
        lambda: CaseActivity.objects.filter(case_id=case_id).update(work=F("work") + 1)
    )


def enqueue(index, *, run_after=None):
    index.token = uuid4()
    index.status = "queued"
    index.save()
    delivery = sync_index
    if run_after is not None and run_after > timezone.now():
        delivery = delivery.using(run_after=run_after)
    delivery.enqueue(str(index.pk), str(index.token))


def needs_wakeup(index):
    # Queued work retains its previous error until a successful delivery.
    # Rotating its token would supersede that job, including delayed retries.
    return index.status == "ready" or (
        index.status == "failed" and index.error_code in ITEM_FAILURES
    )


def retain(index, *, superseded=False):
    """Stop pending workers without authorizing removal of any remote copy."""
    index.token = uuid4()
    index.retired = superseded
    index.status = "retained" if superseded else "paused"
    index.error_code = ""
    index.failures = 0
    index.save()
    if superseded:
        HostedSearchRefresh.objects.filter(index=index).update(superseded=True)


def retire(index, *, schedule_cleanup):
    """Only an explicit index or whole-case deletion creates a cleanup receipt."""
    if index.r2_bucket:
        # A legacy staging bucket and its instance need separate operator review.
        retain(index, superseded=True)
        return
    index.retired = index.cleanup_requested = True
    index.failures = 0
    index.error_code = ""
    HostedSearchSource.objects.filter(index=index).delete()
    HostedSearchRefresh.objects.filter(index=index).update(superseded=True)
    if schedule_cleanup:
        enqueue(index)
    else:
        index.token = uuid4()
        index.status = "failed"
        index.error_code = "search_disabled"
        index.save()


@transaction.atomic
def case_setting_changed(case):
    case = Case.objects.select_for_update().get(pk=case.pk)
    destination = (
        cloudflare.configured_destination() if external_services_allowed(case) else None
    )
    indexes = HostedSearchIndex.objects.select_for_update().filter(case_key=case.pk)
    old = indexes.filter(retired=False).first()
    if not destination:
        if old:
            retain(old)
        return None
    # Re-enabling transfers may unblock an explicitly requested deletion. Never
    # interpret an old disable, account change or source migration as consent.
    for pending in indexes.filter(
        retired=True,
        cleanup_requested=True,
        r2_bucket="",
        error_code__in=("search_disabled", "search_configuration"),
        account=destination["account"],
    ):
        pending.error_code = ""
        pending.failures = 0
        enqueue(pending)
    if case.search_index_deleted:
        return None
    if old:
        if not old.r2_bucket and destination == {
            "account": old.account,
            "namespace": old.namespace,
        }:
            if old.status == "paused" or old.error_code in (
                "search_disabled",
                "search_configuration",
            ):
                old.revision = case.external_ai_revision
                old.failures, old.error_code = 0, ""
                if old.provisioned:
                    HostedSearchRecheck.objects.update_or_create(
                        index=old, defaults={"page": 0}
                    )
                enqueue(old)
            elif old.revision != case.external_ai_revision:
                old.revision = case.external_ai_revision
                if (
                    old.status == "queued"
                    or HostedSearchRecheck.objects.filter(index=old, page=0).exists()
                ):
                    enqueue(old)
                else:
                    old.token = uuid4()
                    old.save(update_fields=["revision", "token"])
            return old
        retain(old, superseded=True)
    index = HostedSearchIndex.objects.create(
        case_key=case.pk,
        revision=case.external_ai_revision,
        **destination,
    )
    enqueue(index)
    return index


def queue_discovery():
    if settings.PANDECT_AIRGAP or not cloudflare.configured_destination():
        return False
    discover_case_indexes.enqueue()
    return True


@worker_ready.connect
def on_worker_ready(sender, **kwargs):
    # This also runs on a plain Celery or Compose restart with no migrations.
    if any(queue.name == "default" for queue in sender.task_consumer.queues):
        queue_discovery()


@task(atomic_dispatch=True)
def discover_case_indexes(after=None):
    """Find enabled cases on release or first configuration without resetting work."""
    destination = cloudflare.configured_destination()
    if settings.PANDECT_AIRGAP or not destination:
        return
    if after is None:
        # A claim is durable before a network operation starts. Give a live
        # worker its normal grace period before checking for lost successors.
        recover_index_deliveries.using(run_after=timezone.now() + CLAIM_GRACE).enqueue()
    indexes = HostedSearchIndex.objects.filter(case_key=OuterRef("pk"), r2_bucket="")
    active = indexes.filter(
        retired=False,
        revision=OuterRef("external_ai_revision"),
        **destination,
    ).exclude(
        Q(status="paused")
        | Q(error_code__in=("search_disabled", "search_configuration"))
        | Q(status="ready", phase__lt=len(material.surfaces()))
    )
    blocked = indexes.filter(
        retired=True,
        cleanup_requested=True,
        account=destination["account"],
        error_code__in=("search_disabled", "search_configuration"),
    )
    cases = Case.objects.filter(
        (Q(search_index_deleted=False) & ~Exists(active)) | Exists(blocked),
        external_ai_enabled=True,
        owner__is_active=True,
        deletion_requested_at=None,
    )
    if after:
        cases = cases.filter(pk__gt=after)
    page = list(cases.order_by("pk").values_list("pk", flat=True)[:51])
    for pk in page[:50]:
        initialize_case_index.enqueue(str(pk))
    if len(page) > 50:
        discover_case_indexes.enqueue(str(page[49]))


def resume_interrupted(index):
    """Rotate only an orphaned delivery token while holding the index lock."""
    if TaskDelivery.objects.filter(
        Q(status=TaskStatus.READY)
        | Q(
            status=TaskStatus.RUNNING,
            started_at__gte=timezone.now() - CLAIM_GRACE,
        ),
        task_path=sync_index.module_path,
        args_kwargs={"args": [str(index.pk), str(index.token)], "kwargs": {}},
    ).exists():
        return False
    # A lost delivery may have uploaded successfully before its receipt committed.
    HostedSearchItem.objects.filter(source__index=index, status="queued").update(
        status="recover"
    )
    enqueue(index)
    return True


@task(atomic_dispatch=True)
def recover_index_deliveries(after=None):
    """Check one page at worker startup. Respect future retries and active claims."""
    destination = cloudflare.configured_destination()
    if settings.PANDECT_AIRGAP or not destination:
        return
    indexes = HostedSearchIndex.objects.filter(
        Q(retired=False, namespace=destination["namespace"])
        | Q(retired=True, cleanup_requested=True),
        Q(status="queued") | Q(status="ready", recheck__page=0),
        account=destination["account"],
        r2_bucket="",
    )
    if after:
        indexes = indexes.filter(pk__gt=after)
    page = list(
        indexes.select_for_update(skip_locked=True, of=("self",)).order_by("pk")[:51]
    )
    for index in page[:50]:
        try:
            if index.retired:
                cloudflare.check_external_services(index)
            else:
                active_case(index)
        except DELIVERY_ERRORS:
            continue
        resume_interrupted(index)
    if len(page) > 50:
        recover_index_deliveries.enqueue(str(page[49].pk))


@task(atomic_dispatch=True, log_target=("Case", "case_id"))
def initialize_case_index(case_id):
    """Authorize a single case again under lock before recording an index intent."""
    case = Case.objects.select_for_update().filter(pk=case_id).first()
    if (
        not case
        or not external_services_allowed(case)
        or not cloudflare.configured_destination()
    ):
        return
    try:
        get_case_for_verified_user(case.owner_id, case.pk, edit=True)
    except PermissionDenied, Http404:
        return
    index = case_setting_changed(case)
    if index and index.status == "ready" and index.phase < len(material.surfaces()):
        # A direct instance from before conversation grouping needs its first
        # inventory comparison. A second startup sees the new queued token.
        HostedSearchRecheck.objects.update_or_create(index=index, defaults={"page": 0})
        enqueue(index)


def insert_sources(index, surface, kind, ids, *, refresh):
    rows = [
        HostedSearchSource(index=index, surface=surface, kind=kind, source_key=pk)
        for pk in ids
    ]
    if rows:
        if refresh and (surface, kind) == conversations.MESSAGE:
            affected = HostedSearchSource.objects.filter(
                index=index,
                surface=surface,
                kind=kind,
                source_key__in=[row.source_key for row in rows],
            )
            conversations.disband(index.pk, affected, withdraw=False)
        HostedSearchSource.objects.bulk_create(
            rows,
            ignore_conflicts=not refresh,
            update_conflicts=refresh,
            update_fields=["dirty", "offset"] if refresh else None,
            unique_fields=["index", "surface", "kind", "source_key"]
            if refresh
            else None,
            batch_size=500,
        )


def _locked_index(case_id):
    return (
        HostedSearchIndex.objects.select_for_update()
        .filter(case_key=case_id, retired=False, r2_bucket="")
        .first()
    )


def invalidate_reply_notes(index):
    # Counts depend on the entire source set, including misses. Replies can
    # also cite other notes. Mark only their notes in SQL and let the ordinary
    # bounded preparation step revalidate the parent and each citation.
    notes = ImportantNote.objects.filter(
        item__case_id=index.case_key, item__chat_turn__isnull=False
    )
    return (
        HostedSearchSource.objects.filter(
            index=index, surface="note", source_key__in=notes.values("pk")
        )
        .exclude(dirty=True, offset=0)
        .update(dirty=True, offset=0)
    )


@transaction.atomic
def recheck_reply_notes(case_id):
    """Changes such as review decisions need no new passage of their own."""
    index = _locked_index(case_id)
    if index and invalidate_reply_notes(index) and needs_wakeup(index):
        enqueue(index)


@transaction.atomic
def changed(case_id, surface, kind, ids, *, new_message=None):
    if not ids:
        return False
    index = _locked_index(case_id)
    if not index:
        return False
    insert_sources(index, surface, kind, ids, refresh=True)
    if surface != "note":
        invalidate_reply_notes(index)
    if new_message is not None:
        conversations.manual_change(index, new_message)
    if needs_wakeup(index):
        enqueue(index)
    return True


@transaction.atomic
def remove_sources(case_id, surface, kind, source_keys):
    """Retire existing receipts, including an upload whose response was lost."""
    index = _locked_index(case_id)
    if not index:
        return
    notes = invalidate_reply_notes(index)
    for keys in batched(source_keys, 500, strict=False):
        sources = HostedSearchSource.objects.filter(
            index=index, surface=surface, kind=kind, source_key__in=keys
        )
        regroup = (surface, kind) == conversations.MESSAGE and conversations.disband(
            index.pk, sources, withdraw=True
        )
        pending = HostedSearchItem.objects.filter(source__in=sources)
        removed = pending.exclude(status="delete").update(status="delete")
        sources.filter(dirty=True).update(dirty=False)
        if index.status == "failed" and (regroup or removed or pending.exists()):
            index.failures = 0
            enqueue(index)
        elif index.status == "ready" and (regroup or removed):
            enqueue(index)
    if notes and needs_wakeup(index):
        enqueue(index)


def prepare_window(case, source):
    found = None
    if (source.surface, source.kind) == conversations.MESSAGE:
        # A previous iteration in this same page can already have grouped it.
        source.refresh_from_db(fields=["dirty", "offset", "group_leader"])
        if not source.dirty:
            return
        if not source.offset:
            source, found = conversations.prepare(case, source)
    items = HostedSearchItem.objects.filter(source=source)
    if found is None:
        found = material.read(case, source, source.offset)
    dates = material.event_dates(case, source, found.locator) if found else None
    if dates is None:
        if items.filter(status__in=("completed", "check")).exists():
            source.unavailable_since_indexing = True
        items.update(status="delete")
        source.dirty = False
    else:
        source.unavailable_since_indexing = False
        identity = {
            "version": found.locator["version"],
            "event_start": dates[0],
            "event_end": dates[1],
        }
        if source.offset == 0:
            items.exclude(**identity).update(status="delete")
        if found.text.strip():
            key = uuid4()
            item, _ = items.get_or_create(
                source=source,
                **identity,
                start=source.offset,
                defaults={
                    "id": key,
                    "key_signature": lambda: receipt_signature(source.index, key.hex),
                    "length": len(found.text),
                    "digest": material.corpus.digest(found.text),
                    "available_at": timezone.now(),
                },
            )
            if item.status == "delete" and item.delete_retry_at is None:
                item.status = "queued"
                item.save(update_fields=["status"])
        source.offset += max(material.WINDOW, len(found.text))
        source.dirty = source.offset < found.locator["length"]
    source.save(
        update_fields=["dirty", "offset", "group_leader", "unavailable_since_indexing"]
    )


def prepare_passages(case, sources, *, limit=PREPARE_LIMIT):
    pending = deque(
        sources.filter(dirty=True).select_related("index").order_by("id")[:limit]
    )
    if not pending:
        return False
    # Checking a file may involve remote storage. Commit the progress of
    # slow reads before starting another window under the same index lock.
    deadline = monotonic() + PREPARE_SECONDS
    for _ in range(limit):
        if not pending:
            break
        source = pending.popleft()
        prepare_window(case, source)
        if monotonic() >= deadline:
            break
        if source.dirty:
            pending.append(source)
    return True


def usable_chunks(value):
    chunks = value.get("chunks_count")
    return type(chunks) is int and chunks > 0 and not value.get("warnings")


def receipt(index, item, value, *, attempted_at=None, upload=None):
    if (
        not isinstance(value, dict)
        or value.get("key") != item.filename
        or value.get("source_id") not in (None, "builtin")
        or not isinstance(value.get("id"), str)
    ):
        raise HostedSearchError("search_response_invalid")
    cloudflare.item_path(value["id"])
    if item.remote_id and item.remote_id != value["id"]:
        raise HostedSearchError("search_inventory_changed")
    status = value.get("status")
    if not isinstance(status, str) or status not in {
        "queued",
        "running",
        "completed",
        "error",
        "skipped",
        "outdated",
    }:
        raise HostedSearchError("search_response_invalid")
    # A synchronous POST may omit the optional listing fields. Recovery
    # and polling need positive proof of the exact size and search filters.
    if (
        status == "completed"
        and upload is not None
        and (attempted_at is None or "metadata" in value or "file_size" in value)
        and not material.matches_upload(upload, value)
    ):
        raise HostedSearchError("search_inventory_changed")
    previous = item.status
    item.remote_id = value["id"]
    item.status = {
        "queued": "poll",
        "running": "poll",
        "skipped": "error",
        "outdated": "error",
    }.get(status, status)
    now = timezone.now()
    # Older receipts and recovered uploads with no recorded attempt get a
    # polling deadline from their first confirmed remote status.
    item.attempt_started_at = attempted_at or item.attempt_started_at or now
    if item.status == "poll" and item.attempt_started_at < now - timedelta(days=1):
        item.status = "error"
    if (
        value.get("warnings")
        or value.get("next_action") == "DELETE"
        or (item.status == "completed" and not usable_chunks(value))
    ):
        item.status = "error"
    if item.status == "completed" and previous not in ("completed", "check"):
        # Only a newly usable passage advances this clock. A repeated poll,
        # accepted upload, or inventory scan is not indexing progress.
        index.progressed_at = now
    item.checked_at = now
    item.upload_retry_at, item.upload_failures = None, 0
    item.save(
        update_fields=[
            "remote_id",
            "status",
            "attempt_started_at",
            "checked_at",
            "upload_retry_at",
            "upload_failures",
        ]
    )


def remote_item(index, item):
    listing = cloudflare.request(
        index, "GET", "/items?source=builtin&key=" + item.filename
    )
    if not isinstance(listing, list):
        raise HostedSearchError("search_response_invalid")
    if not listing:
        return None
    row = listing[0]
    if (
        len(listing) != 1
        or not isinstance(row, dict)
        or row.get("key") != item.filename
        or row.get("source_id") not in (None, "builtin")
        or (item.remote_id and row.get("id") != item.remote_id)
    ):
        raise HostedSearchError("search_inventory_changed")
    cloudflare.item_path(row.get("id"))
    return row


def retryable_deletions(items):
    return items.filter(status="delete", delete_failures__lte=len(RETRY_DELAYS))


def due_deletions(items, now):
    return retryable_deletions(items).filter(
        Q(delete_retry_at__isnull=True) | Q(delete_retry_at__lte=now)
    )


def exhausted_deletions():
    return Q(status="delete", delete_failures__gt=len(RETRY_DELAYS))


def reset_delete_retries(items):
    # Retain the timestamp as a fence against reusing an attempted delete.
    items.filter(status="delete", delete_retry_at__isnull=False).update(
        delete_failures=0, delete_retry_at=timezone.now()
    )


def read_deletion_target(index, item, remote_id):
    active_case(index)
    current = cloudflare.request(
        index, "GET", cloudflare.item_path(remote_id), missing_ok=True
    )
    # Only an older, unsigned upload can have a legacy null source.
    allowed_sources = ("builtin",) if item.key_signature else (None, "builtin")
    if current is not None and (
        not isinstance(current, dict)
        or current.get("id") != remote_id
        or current.get("key") != item.filename
        or current.get("source_id") not in allowed_sources
    ):
        raise HostedSearchError("search_response_invalid")
    return current


def verify_remote_content(index, item, remote_id):
    """A lost upload receipt needs a content check before use or withdrawal."""
    active_case(index)
    content = cloudflare.request(
        index, "GET", cloudflare.item_path(remote_id) + "/download"
    )
    if not isinstance(content, bytes) or sha256(content).hexdigest() != item.digest:
        raise HostedSearchError("search_inventory_changed")


def delete_remote_passage(index, item):
    """Return the remote ID only when the provider confirms deletion is pending."""
    remote_id = item.remote_id
    if not remote_id:
        # A timed-out upload may have succeeded with a lost receipt.
        active_case(index)
        row = remote_item(index, item)
        if row is None:
            return None
        remote_id = row["id"]
        verify_remote_content(index, item, remote_id)
    current = read_deletion_target(index, item, remote_id)
    if current is None:
        return None
    if current.get("next_action") == "DELETE":
        return remote_id
    active_case(index)
    try:
        cloudflare.request(
            index, "DELETE", cloudflare.item_path(remote_id), missing_ok=True
        )
    except HostedSearchError as error:
        if error.code != "search_unavailable":
            raise
        current = read_deletion_target(index, item, remote_id)
        if current is not None:
            if current.get("next_action") != "DELETE":
                raise
            return remote_id
    else:
        if read_deletion_target(index, item, remote_id) is not None:
            return remote_id
    return None


def apply_passage_deletion(item, pending_id):
    if pending_id is not None:
        item.remote_id = pending_id
        item.delete_failures += 1
        item.delete_retry_at = timezone.now() + timedelta(
            seconds=(*RETRY_DELAYS, 0)[item.delete_failures - 1]
        )
        item.save(update_fields=["remote_id", "delete_failures", "delete_retry_at"])
        return
    if item.delete_retry_at is not None:
        # A restore can make this source eligible while Cloudflare is deleting
        # the old item. Reprepare it using a fresh receipt key.
        HostedSearchSource.objects.filter(pk=item.source_id).update(
            dirty=True, offset=0
        )
    item.delete()


def delete_passage(index, item):
    apply_passage_deletion(item, delete_remote_passage(index, item))


def upload_file(index, item):
    case = active_case(index)
    upload = material.current_upload(case, item)
    if upload is None:
        item.status = "delete"
        item.save(update_fields=["status"])
        item.source.dirty, item.source.offset = True, 0
        item.source.save(update_fields=["dirty", "offset"])
        return None
    if item.status == "recover" or (index.failures and item.status == "queued"):
        row = remote_item(index, item)
        if row:
            verify_remote_content(index, item, row["id"])
            receipt(index, item, row, upload=upload)
            return None
    return upload


def send_file(index, file, **kwargs):
    return cloudflare.request(
        index,
        "POST",
        "/items",
        file=file,
        authorize_transfer=lambda: active_case(index),
        **kwargs,
    )


def request_in_thread(operation, *args, **kwargs):
    # Threads use independent connections to recheck the grant. The caller
    # holds the index lock and owns receipt writes and post-commit accounting.
    try:
        return operation(*args, **kwargs)
    finally:
        connections.close_all()


@task(atomic_dispatch=True, log_target=("Case", "case_id"))
def retry_usage(case_id, receipts):
    cloudflare.record_usage_batch(case_id, receipts)


def defer_upload(item, error, attempted_at):
    if getattr(error, "code", None) not in {
        "search_unavailable",
        "search_response_invalid",
        "search_inventory_changed",
    }:
        return error
    # File-specific failures must not strand unrelated work. On the next
    # attempt check the exact key before considering another POST.
    item.upload_failures += 1
    item.attempt_started_at = item.attempt_started_at or attempted_at
    if item.upload_failures <= len(RETRY_DELAYS):
        item.status = "recover"
        item.upload_retry_at = timezone.now() + timedelta(
            seconds=RETRY_DELAYS[item.upload_failures - 1]
        )
    else:
        item.status = "error"
        item.upload_retry_at = None
    item.save(
        update_fields=[
            "status",
            "attempt_started_at",
            "upload_failures",
            "upload_retry_at",
        ]
    )
    return None


def finish_upload(index, item, file, response, attempted_at):
    try:
        receipt(index, item, response(), attempted_at=attempted_at, upload=file)
    except DELIVERY_ERRORS as exc:
        return defer_upload(item, exc, attempted_at)
    return None


def send_passages(index, pending):
    files = []
    attempted_at = timezone.now()
    for item in pending:
        try:
            if file := upload_file(index, item):
                files.append((item, file))
        except DELIVERY_ERRORS as exc:
            if defer_upload(item, exc, attempted_at):
                raise
    if not files:
        return
    if len(files) == 1:
        item, file = files[0]
        if error := finish_upload(
            index, item, file, lambda: send_file(index, file), attempted_at
        ):
            raise error
        return
    errors = []
    attempts = []
    with ThreadPoolExecutor(max_workers=TRANSFER_LIMIT) as pool:
        uploads = []
        for item, file in files:
            usage = []
            future = pool.submit(
                request_in_thread, send_file, index, file, usage_callback=usage.append
            )
            uploads.append((item, file, future, usage))
        for item, file, future, usage in uploads:
            if error := finish_upload(index, item, file, future.result, attempted_at):
                errors.append(error)
            attempts.extend(usage)
    cloudflare.defer_usage(index.case_key, attempts)
    raise_batch_error(errors)


def raise_batch_error(errors):
    if not errors:
        return
    for error in errors:
        if getattr(error, "code", None) == "search_quota":
            raise error
    # A provider cooldown takes priority over ordinary errors and local deferrals.
    throttled = [err for err in errors if getattr(err, "provider_throttled", False)]
    if throttled:
        raise max(throttled, key=lambda err: err.retry_at)
    raise next((err for err in errors if not getattr(err, "retry_at", None)), errors[0])


def delete_passages(index, pending):
    if len(pending) == 1:
        delete_passage(index, pending[0])
        return
    errors = []
    with ThreadPoolExecutor(max_workers=TRANSFER_LIMIT) as pool:
        futures = [
            pool.submit(request_in_thread, delete_remote_passage, index, item)
            for item in pending
        ]
        for item, future in zip(pending, futures, strict=True):
            try:
                pending_id = future.result()
            except DELIVERY_ERRORS as exc:
                errors.append(exc)
            else:
                apply_passage_deletion(item, pending_id)
    raise_batch_error(errors)


def list_passage_statuses(index, targets=()):
    params = {"source": "builtin", "per_page": STATUS_LIMIT}
    if targets:
        # Signed keys exceed the 64-byte metadata filter limit. Narrow the
        # listing by whole seconds, then match full IDs and keys as usual.
        seconds = [floor(item.available_at.timestamp()) for item in targets]
        params["metadata_filter"] = json.dumps(
            {"pub": {"$gte": min(seconds), "$lt": max(seconds) + 1}},
            separators=(",", ":"),
        )
    else:
        params["sort_by"] = "modified_at"
    active_case(index)
    listing = cloudflare.request(index, "GET", "/items?" + urlencode(params))
    if not isinstance(listing, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("id"), str)
        for row in listing
    ):
        raise HostedSearchError("search_response_invalid")
    return {row["id"]: row for row in listing}


def poll_receipt(index, case, item, value):
    if value.get("status") != "completed":
        receipt(index, item, value)
        return
    # A poll may finish an upload recovered while processing was still
    # underway. Check retained text locally, without probing media storage.
    try:
        upload = material.current_upload(case, item, local=True)
        if upload is None:
            raise HostedSearchError("search_inventory_changed")
        receipt(index, item, value, upload=upload)
    except HostedSearchError as error:
        if defer_upload(item, error, timezone.now()):
            raise


def reconcile_statuses(index, case, items, by_id):
    missing = []
    for item in items:
        if item.remote_id in by_id:
            poll_receipt(index, case, item, by_id[item.remote_id])
        else:
            missing.append(item)
    return missing


def check_passages(index, due, neighbors):
    case = active_case(index)
    missing = due
    candidates = due + neighbors
    if len(candidates) > 1:
        statuses = list_passage_statuses(index)
        missing = reconcile_statuses(index, case, due, statuses)
        reconcile_statuses(index, case, neighbors, statuses)
        if len(missing) > STATUS_FALLBACK_LIMIT:
            # The newest page can omit older receipts that are still due.
            statuses = list_passage_statuses(index, missing)
            missing = reconcile_statuses(index, case, missing, statuses)
    # A list response cannot establish absence. Confirm due misses by ID.
    for item in missing[:STATUS_FALLBACK_LIMIT]:
        active_case(index)
        value = cloudflare.request(
            index, "GET", cloudflare.item_path(item.remote_id), missing_ok=True
        )
        if value is None:
            # Even a missing ID cannot establish that the exact key is free.
            item.status, item.remote_id = "recover", ""
            item.save(update_fields=["status", "remote_id"])
        else:
            if not isinstance(value, dict) or value.get("id") != item.remote_id:
                raise HostedSearchError("search_response_invalid")
            poll_receipt(index, case, item, value)


def discover_sources(index, case):
    surface, kind = material.surfaces()[index.phase]
    all_rows = material.rows(case, surface, kind)
    if index.cursor:
        all_rows = all_rows.filter(pk__gt=index.cursor)
    ids = list(all_rows.order_by("pk").values_list("pk", flat=True)[:500])
    insert_sources(index, surface, kind, ids, refresh=False)
    if len(ids) == 500:
        index.cursor = ids[-1]
    else:
        index.phase += 1
        index.cursor = None


def sources_with_receipts(index):
    sources = HostedSearchSource.objects.filter(index=index)
    receipts = HostedSearchItem.objects.filter(source_id=OuterRef("pk"))
    return sources.filter(Exists(receipts.exclude(status="queued")), offset=0)


@contextmanager
def defer_inventory_confirmation(items, candidates, rechecking):
    try:
        yield
    finally:
        if rechecking:
            # Upload and poll acknowledgements may cover only part of a batch.
            # Their delivery status alone cannot verify the canonical metadata.
            items.filter(
                pk__in=[item.pk for item in candidates], status="completed"
            ).update(status="check")


def _before_inventory_change(index, rechecking):
    # The Items API uses page numbers. Uploading a newer item or withdrawing
    # an older one can move a different item across the last checked boundary.
    # Keep any pinned repair target, then verify membership from the first page.
    if rechecking and index.recheck.page > 1:
        index.recheck.page = 1
        index.recheck.save(update_fields=["page"])


def advance_passages(index, case, *, refresh_page=None, rechecking=False):
    from .archive import apply_refresh

    sources = HostedSearchSource.objects.filter(index=index)
    items = HostedSearchItem.objects.filter(source__index=index)
    now = timezone.now()
    delete_limit = TRANSFER_LIMIT if rechecking else 1
    if pending := list(due_deletions(items, now).order_by("pk")[:delete_limit]):
        _before_inventory_change(index, rechecking)
        delete_passages(index, pending)
        return 0
    # Recheck existing remote material before polling or uploading unrelated work.
    # Only the first window needs to decide which earlier receipts are obsolete.
    if prepare_passages(case, sources_with_receipts(index)):
        return 0
    if apply_refresh(index, case, refresh_page):
        return 0
    # When the oldest check is due, reconcile neighboring receipts in the same
    # request so recently submitted items do not each trigger their own poll.
    checks = (
        items.filter(status__in=("poll", "check"))
        .select_related("source")
        .order_by("checked_at", "pk")
    )
    if rechecking:
        # A full inventory checks these in provider pages of 50.
        checks = checks.exclude(status="check")
    due = checks.filter(
        Q(status="check") | Q(checked_at__lte=timezone.now() - POLL_INTERVAL)
    )
    if pending_checks := list(due[:STATUS_LIMIT]):
        neighbors = list(
            checks.exclude(pk__in=[item.pk for item in pending_checks])[
                : STATUS_LIMIT - len(pending_checks)
            ]
        )
        with defer_inventory_confirmation(
            items, pending_checks + neighbors, rechecking
        ):
            check_passages(index, pending_checks, neighbors)
        return 0

    uploads = (
        items.filter(status__in=("queued", "recover"))
        .filter(Q(upload_retry_at__isnull=True) | Q(upload_retry_at__lte=now))
        .select_related("source")
        .order_by("checked_at", "pk")
    )
    pending = list(uploads[:TRANSFER_LIMIT])
    if len(pending) < TRANSFER_LIMIT and prepare_passages(case, sources):
        # Commit newly staged receipt keys before any upload can reach Cloudflare.
        return 0
    if pending:
        _before_inventory_change(index, rechecking)
        with defer_inventory_confirmation(items, pending, rechecking):
            send_passages(index, pending)
        return 0
    if index.phase < len(material.surfaces()):
        discover_sources(index, case)
        return 0
    wakeups = []
    if retry_at := (
        items.filter(status="recover", upload_retry_at__isnull=False)
        .order_by("upload_retry_at")
        .values_list("upload_retry_at", flat=True)
        .first()
    ):
        wakeups.append(retry_at)
    if oldest := checks.first():
        wakeups.append(oldest.checked_at + POLL_INTERVAL)
    if next_delete := (
        retryable_deletions(items)
        .filter(delete_retry_at__isnull=False)
        .order_by("delete_retry_at")
        .values_list("delete_retry_at", flat=True)
        .first()
    ):
        wakeups.append(next_delete)
    return (
        max(0, ceil((min(wakeups) - timezone.now()).total_seconds()))
        if wakeups
        else None
    )


def step(index, *, refresh_page=None):
    from .recheck import compare_page, restart

    if index.retired:
        cloudflare.check_external_services(index)
        cloudflare.request(index, "DELETE", missing_ok=True)
        if cloudflare.request(index, "GET", missing_ok=True) is not None:
            raise HostedSearchError("search_cleanup_pending")
        index.delete()
        return False
    case = active_case(index)
    checkpoint = getattr(index, "recheck", None)
    rechecking = checkpoint is not None and checkpoint.page is not None
    delay = 0
    if rechecking and checkpoint.page == 0:
        restart(index, checkpoint)
    elif not index.provisioned and (
        HostedSearchItem.objects.filter(source__index=index).exists()
        or (rechecking and (checkpoint.rechecked_at or index.progressed_at))
    ):
        # A case with no eligible text does not consume a remote instance.
        cloudflare.ensure_instance(index, lambda: active_case(index))
        index.provisioned = True
    else:
        delay = advance_passages(
            index, case, refresh_page=refresh_page, rechecking=rechecking
        )
    if delay is None:
        items = HostedSearchItem.objects.filter(source__index=index)
        if rechecking and not index.provisioned:
            checkpoint.page = None
            checkpoint.save(update_fields=["page"])
            rechecking = False
        if not rechecking or compare_page(case, index, checkpoint, items):
            index.error_code = ""
            if items.filter(exhausted_deletions()).exists():
                index.error_code = "search_delete_failed"
            elif items.filter(status="error").exists():
                index.error_code = "search_item_failed"
            index.status = "failed" if index.error_code else "ready"
            index.save()
            return True
        delay = 0
    had_error = bool(index.error_code)
    index.failures = 0
    index.error_code = ""
    enqueue(
        index, run_after=timezone.now() + timedelta(seconds=delay) if delay else None
    )
    return delay == 0 or had_error


@task(log_target=("HostedSearchIndex", "index_id"))
def sync_index(index_id, token):
    from .archive import plan_refresh

    # Graph discovery can touch older run manifests. Do that read before taking
    # the index lock, then confirm the index and refresh rows before writing.
    preparation_error = None
    try:
        refresh_page = plan_refresh(index_id, token)
    except HostedSearchError as error:
        refresh_page = None
        preparation_error = error
    except PermissionDenied, Http404:
        refresh_page = None  # The ordinary step rechecks access and records retries.
    # Serialize delivery with disable and deletion. A timeout can replay only the
    # same instance or immutable item key, including after a process crash.
    with transaction.atomic():
        index = (
            HostedSearchIndex.objects.select_for_update(no_key=True)
            .filter(pk=index_id, token=token)
            .first()
        )
        if (
            index is None
            or index.r2_bucket
            or index.status == "paused"
            or (index.retired and not index.cleanup_requested)
        ):
            return "superseded"
        index_key = index.pk
        was_provisioned = index.provisioned
        initial_phase = index.phase
        try:
            if preparation_error:
                raise preparation_error
            progress_changed = step(index, refresh_page=refresh_page)
        except DELIVERY_ERRORS as exc:
            progress_changed = True
            index.error_code = getattr(exc, "code", "search_disabled")
            retry_at = getattr(exc, "retry_at", None)
            if index.error_code in (
                "search_disabled",
                "search_configuration",
                "search_quota",
            ):
                index.token = uuid4()
                index.status = "failed"
                index.save()
            elif retry_at and not exc.provider_throttled:
                # Local pacing is ordinary queueing. A peer upload can use up
                # the wait before the batch finishes.
                index.error_code = ""
                enqueue(index, run_after=retry_at)
            else:
                index.failures += 1
                if index.failures <= len(RETRY_DELAYS):
                    backoff = timezone.now() + timedelta(
                        seconds=RETRY_DELAYS[index.failures - 1]
                    )
                    enqueue(index, run_after=max(backoff, retry_at or backoff))
                else:
                    index.token = uuid4()
                    index.status = "failed"
                    index.save()
        if progress_changed and not index.retired:
            activity_changed(index)
    if index.pk is None:
        event = "removed"
    elif index.status in ("ready", "failed"):
        event = index.status
    elif index.error_code:
        event = "retry_scheduled"
    elif index.provisioned and not was_provisioned:
        event = "provisioned"
    elif index.phase != initial_phase:
        event = "discovery_progress"
    else:
        return index.status
    code = index.error_code
    if code and code not in LOGGABLE_ERRORS:
        code = "search_failed"
    logger.log(
        logging.WARNING if event in ("failed", "retry_scheduled") else logging.INFO,
        "Hosted search event=%s target=HostedSearchIndex/%s case_id=%s "
        "phase=%s failures=%s retired=%s error_code=%s",
        event,
        index_key,
        index.case_key,
        index.phase,
        index.failures,
        index.retired,
        code or "-",
    )
    return index.status
