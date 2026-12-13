"""Transactional delivery of private search instances and versioned passage windows."""

import json
import logging
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from itertools import batched
from math import ceil
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from django.utils import timezone

from cases.external import external_services_allowed
from cases.models import Case, CaseActivity
from core.models import (
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRecheck,
    HostedSearchRefresh,
    HostedSearchSource,
)
from core.task_delivery import task

from . import cloudflare, material, r2
from .cloudflare import HostedSearchError
from .policy import active_case
from .receipt_keys import receipt_signature

PREPARE_LIMIT = 16
PREPARE_SECONDS = 10
TRANSFER_LIMIT = 4
STATUS_LIMIT = 50
# Cloudflare accepts at most ten values in an item metadata $in filter.
STATUS_FILTER_LIMIT = 10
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


def retire(index, *, schedule_cleanup):
    index.retired = True
    index.failures = 0
    index.error_code = ""
    index.r2_sync = {}
    # Keep only the cleanup destination when search is disabled or rerouted.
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
    if destination:
        paused = HostedSearchIndex.objects.select_for_update().filter(
            case_key=case.pk,
            retired=True,
            error_code="search_disabled",
            account=destination["account"],
        )
        for index in paused:
            index.error_code = ""
            index.failures = 0
            enqueue(index)
    live = HostedSearchIndex.objects.select_for_update().filter(
        case_key=case.pk, retired=False
    )
    for old in live:
        if destination == {
            "account": old.account,
            "namespace": old.namespace,
        }:
            if old.error_code == "search_disabled":
                old.revision = case.external_ai_revision
                old.failures, old.error_code = 0, ""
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
        retire(
            old,
            schedule_cleanup=bool(
                destination and destination["account"] == old.account
            ),
        )
    if not destination:
        return None
    try:
        bucket = r2.configured_source(destination["account"])
    except HostedSearchError:
        # An incomplete optional destination must not roll back a local case.
        return None
    if HostedSearchIndex.objects.filter(revision=case.external_ai_revision).exists():
        case.external_ai_revision = uuid4()
        case.save(update_fields=["external_ai_revision"])
    index = HostedSearchIndex.objects.create(
        case_key=case.pk,
        revision=case.external_ai_revision,
        r2_bucket=bucket,
        **destination,
    )
    enqueue(index)
    return index


def insert_sources(index, surface, kind, ids, *, refresh):
    rows = [
        HostedSearchSource(index=index, surface=surface, kind=kind, source_key=pk)
        for pk in ids
    ]
    if rows:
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


@transaction.atomic
def changed(case_id, surface, kind, ids):
    if not ids:
        return False
    index = (
        HostedSearchIndex.objects.select_for_update()
        .filter(case_key=case_id, retired=False)
        .first()
    )
    if not index:
        return False
    insert_sources(index, surface, kind, ids, refresh=True)
    if needs_wakeup(index):
        enqueue(index)
    return True


@transaction.atomic
def remove_sources(case_id, surface, kind, source_keys):
    """Retire existing receipts, including an upload whose response was lost."""
    index = (
        HostedSearchIndex.objects.select_for_update()
        .filter(case_key=case_id, retired=False)
        .first()
    )
    if not index:
        return
    for keys in batched(source_keys, 500, strict=False):
        sources = HostedSearchSource.objects.filter(
            index=index, surface=surface, kind=kind, source_key__in=keys
        )
        pending = HostedSearchItem.objects.filter(source__in=sources)
        removed = pending.exclude(status="delete").update(status="delete")
        sources.filter(dirty=True).update(dirty=False)
        if index.status == "failed" and (removed or pending.exists()):
            index.failures = 0
            enqueue(index)
        elif index.status == "ready" and removed:
            enqueue(index)


def prepare_window(case, source):
    items = HostedSearchItem.objects.filter(source=source)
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
        source.offset += material.WINDOW
        source.dirty = source.offset < found.locator["length"]
    source.save(update_fields=["dirty", "offset", "unavailable_since_indexing"])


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


def receipt(item, value, *, attempted_at=None):
    if (
        not isinstance(value, dict)
        or value.get("key") != item.filename
        or not isinstance(value.get("id"), str)
    ):
        raise HostedSearchError("search_response_invalid")
    cloudflare.item_path(value["id"])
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
    if value.get("warnings"):
        item.status = "error"
    item.checked_at = now
    item.save(update_fields=["remote_id", "status", "attempt_started_at", "checked_at"])


def remote_item(index, item):
    listing = cloudflare.request(
        index, "GET", "/items?source=builtin&key=" + item.filename
    )
    if not isinstance(listing, list):
        raise HostedSearchError("search_response_invalid")
    for row in listing:
        if not isinstance(row, dict):
            raise HostedSearchError("search_response_invalid")
        if row.get("key") == item.filename:
            return row
    return None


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
    if current is not None and (
        not isinstance(current, dict)
        or current.get("id") != remote_id
        or current.get("key") != item.filename
    ):
        raise HostedSearchError("search_response_invalid")
    return current


def delete_remote_passage(index, item):
    """Return the remote ID only when the provider confirms deletion is pending."""
    remote_id = item.remote_id
    if not remote_id:
        # A timed-out upload may have succeeded with a lost receipt.
        active_case(index)
        row = remote_item(index, item)
        if row is None:
            return None
        remote_id = row.get("id")
        if not isinstance(remote_id, str):
            raise HostedSearchError("search_response_invalid")
    if item.delete_retry_at is not None:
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
    if item.status == "recover" or (index.failures and item.status == "queued"):
        row = remote_item(index, item)
        if row:
            receipt(item, row)
            return None
    upload = material.current_upload(case, item)
    if upload is None:
        item.status = "delete"
        item.save(update_fields=["status"])
        item.source.dirty, item.source.offset = True, 0
        item.source.save(update_fields=["dirty", "offset"])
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


def finish_upload(item, response, attempted_at):
    try:
        receipt(item, response(), attempted_at=attempted_at)
    except DELIVERY_ERRORS as exc:
        if not getattr(exc, "retry_at", None):
            # Either peer may have reached Cloudflare before an error was observed.
            item.status = "recover"
            item.attempt_started_at = attempted_at
            item.save(update_fields=["status", "attempt_started_at"])
        return exc
    return None


def send_passages(index, pending):
    files = [(item, file) for item in pending if (file := upload_file(index, item))]
    if not files:
        return
    attempted_at = timezone.now()
    if len(files) == 1:
        item, file = files[0]
        if error := finish_upload(item, lambda: send_file(index, file), attempted_at):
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
            uploads.append((item, future, usage))
        for item, future, usage in uploads:
            if error := finish_upload(item, future.result, attempted_at):
                errors.append(error)
            attempts.extend(usage)
    cloudflare.defer_usage(index.case_key, attempts)
    raise_batch_error(errors)


def raise_batch_error(errors):
    if not errors:
        return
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
        params["metadata_filter"] = json.dumps(
            {"filename": {"$in": [item.filename for item in targets]}},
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


def reconcile_statuses(items, by_id):
    missing = []
    for item in items:
        if item.remote_id in by_id:
            receipt(item, by_id[item.remote_id])
        else:
            missing.append(item)
    return missing


def check_passages(index, due, neighbors):
    missing = due
    candidates = due + neighbors
    if len(candidates) > 1:
        targeted = len(candidates) <= STATUS_FILTER_LIMIT
        statuses = list_passage_statuses(index, candidates if targeted else ())
        missing = reconcile_statuses(due, statuses)
        reconcile_statuses(neighbors, statuses)
        if not targeted and len(missing) > STATUS_FALLBACK_LIMIT:
            # The newest page can omit older receipts that are still due.
            targets = missing[:STATUS_FILTER_LIMIT]
            statuses = list_passage_statuses(index, targets)
            missing = (
                reconcile_statuses(targets, statuses) + missing[STATUS_FILTER_LIMIT:]
            )
    # A list response cannot establish absence. Confirm due misses by ID.
    for item in missing[:STATUS_FALLBACK_LIMIT]:
        active_case(index)
        value = cloudflare.request(
            index, "GET", cloudflare.item_path(item.remote_id), missing_ok=True
        )
        if value is None:
            item.status, item.remote_id = "queued", ""
            item.save(update_fields=["status", "remote_id"])
        else:
            if not isinstance(value, dict) or value.get("id") != item.remote_id:
                raise HostedSearchError("search_response_invalid")
            receipt(item, value)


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


def advance_passages(index, case, *, refresh_page=None, rechecking=False):
    from .archive import apply_refresh

    sources = HostedSearchSource.objects.filter(index=index)
    items = HostedSearchItem.objects.filter(source__index=index)
    now = timezone.now()
    delete_limit = TRANSFER_LIMIT if rechecking else 1
    if pending := list(due_deletions(items, now).order_by("pk")[:delete_limit]):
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
    checks = items.filter(status__in=("poll", "check")).order_by("checked_at", "pk")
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
        .select_related("source")
        .order_by("checked_at", "pk")
    )
    pending = list(uploads[:TRANSFER_LIMIT])
    if len(pending) < TRANSFER_LIMIT and prepare_passages(case, sources):
        # Commit newly staged receipt keys before any upload can reach Cloudflare.
        return 0
    if pending:
        with defer_inventory_confirmation(items, pending, rechecking):
            send_passages(index, pending)
        return 0
    if index.phase < len(material.surfaces()):
        discover_sources(index, case)
        return 0
    wakeups = []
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
    from .recheck import compare_page, has_unsent_r2_changes, restart

    if index.retired:
        cloudflare.check_external_services(index)
        if not index.r2_sync.get("instance_removed"):
            cloudflare.request(index, "DELETE", missing_ok=True)
            if cloudflare.request(index, "GET", missing_ok=True) is not None:
                raise HostedSearchError("search_cleanup_pending")
            if index.r2_bucket:
                index.r2_sync = {"instance_removed": True}
        if index.r2_bucket and not r2.purge(index):
            index.failures = 0
            index.error_code = ""
            enqueue(index)
            return False
        index.delete()
        return False
    case = active_case(index)
    checkpoint = getattr(index, "recheck", None)
    rechecking = checkpoint is not None and checkpoint.page is not None
    delay = 0
    if (
        rechecking
        and checkpoint.page == 0
        and (not index.r2_sync.get("batch") or index.status == "failed")
        and not has_unsent_r2_changes(index)
    ):
        restart(index, checkpoint)
    elif not index.provisioned:
        cloudflare.ensure_instance(index, lambda: active_case(index))
        index.provisioned = True
    elif index.r2_bucket:
        from .r2_reconciliation import advance

        delay = advance(index, case, refresh_page=refresh_page, checkpoint=checkpoint)
    else:
        delay = advance_passages(
            index, case, refresh_page=refresh_page, rechecking=rechecking
        )
    if delay is None:
        items = HostedSearchItem.objects.filter(source__index=index)
        if (
            index.r2_bucket
            or not rechecking
            or compare_page(case, index, checkpoint, items)
        ):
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
        if index is None:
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
            if index.error_code == "search_disabled":
                index.status = "failed"
                index.save()
            elif retry_at and not exc.provider_throttled:
                # A peer upload can use up the wait before the batch finishes.
                enqueue(index, run_after=retry_at)
            else:
                index.failures += 1
                if index.failures <= len(RETRY_DELAYS):
                    backoff = timezone.now() + timedelta(
                        seconds=RETRY_DELAYS[index.failures - 1]
                    )
                    enqueue(index, run_after=max(backoff, retry_at or backoff))
                else:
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
