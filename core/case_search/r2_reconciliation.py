"""Reconcile immutable case passages through a private R2 source."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from math import ceil
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from core.models import HostedSearchItem, HostedSearchSource

from . import cloudflare, lifecycle, material, r2
from .cloudflare import HostedSearchError
from .receipt_keys import RECEIPT_FILENAME, is_signed_receipt

WRITE_WORKERS = 8
WRITE_PAGE = 32
EXACT_CHECK_LIMIT = 8
SYNC_POLL_SECONDS = 30
SYNC_STAGING_WINDOW = timedelta(minutes=5)
SYNC_DEADLINE = timedelta(days=1)


def authorize_staging(index):
    cloudflare.assert_r2_route(index)
    r2.verify_private(index)
    lifecycle.active(index)


def put_passage(index, file, record_usage):
    lifecycle.active(index)
    r2.put(index, file, usage_callback=record_usage)


def stage_uploads(index, case, items):
    authorize_staging(index)
    files = []
    for item in items:
        file = material.current_upload(case, item)
        if file is None:
            HostedSearchSource.objects.filter(pk=item.source_id).update(
                dirty=True, offset=0
            )
            item.status = "delete"
            item.save(update_fields=["status"])
        else:
            files.append((item, file))
    errors = []
    with ThreadPoolExecutor(max_workers=WRITE_WORKERS) as pool:
        uploads = []
        for item, file in files:
            usage = []
            future = pool.submit(
                lifecycle.request_in_thread, put_passage, index, file, usage.append
            )
            uploads.append((item, future, usage))
        for item, future, usage in uploads:
            try:
                future.result()
            except lifecycle.DELIVERY_ERRORS as error:
                errors.append(error)
            else:
                item.status = "poll"
                item.attempt_started_at = timezone.now()
                item.remote_id = ""
                item.save(update_fields=["status", "attempt_started_at", "remote_id"])
            for record in usage:
                transaction.on_commit(record)
    lifecycle.raise_batch_error(errors)


def audit_source(index, items, checkpoint):
    authorize_staging(index)
    filenames, continuation = r2.list_page(index, checkpoint.r2_cursor or None)
    keys = {filename: RECEIPT_FILENAME.fullmatch(filename) for filename in filenames}
    if any(match is None for match in keys.values()):
        raise HostedSearchError("search_inventory_unmanaged")
    by_key = {
        item.pk.hex: item.filename
        for item in items.filter(pk__in=[match[1] for match in keys.values()])
    }
    obsolete = []
    for filename, match in keys.items():
        if by_key.get(match[1]) == filename:
            continue
        if match[1] in by_key or not is_signed_receipt(index, match):
            raise HostedSearchError("search_inventory_unmanaged")
        obsolete.append(filename)
    if obsolete:
        lifecycle.active(index)
        r2.delete(index, obsolete)
    checkpoint.r2_cursor = continuation or ""
    checkpoint.page = 1 if continuation else 2
    checkpoint.save(update_fields=["r2_cursor", "page"])


def wait_for_inventory(state):
    # A mutable offset listing may shift while the provider applies the job.
    # Start a fresh scan and use a new timestamp to discard old observations.
    for field in ("scan_at", "page", "total"):
        state.pop(field, None)
    return SYNC_POLL_SECONDS


def verify_receipt(case, item, filename, row):
    if (
        row.get("next_action") == "DELETE"
        or row.get("status") in ("queued", "running")
        or (item.status == "delete" and item.r2_removed)
    ):
        return False
    if (
        item.status in ("poll", "check")
        and row.get("status") == "completed"
        and not material.matches_passage(case, item, row)
    ):
        if material.current_upload(case, item) is not None:
            raise HostedSearchError("search_inventory_changed")
        # A local change happened while the source job was running.
        item.status = "delete"
    if item.status in ("delete", "queued", "recover"):
        # Track observed keys without making later mutations searchable.
        item.remote_id, item.checked_at = row["id"], timezone.now()
        item.save(update_fields=["status", "remote_id", "checked_at"])
    else:
        lifecycle.receipt(item, {**row, "key": filename})
    return True


def confirm_removed(items):
    # Keep the source so an intervening restoration can prepare a fresh key.
    HostedSearchSource.objects.filter(pk__in=items.values("source_id")).update(
        dirty=True, offset=0
    )
    items.delete()


def verify_small_delta(index, case, items, pending):
    waiting = []
    confirmed = []
    for item in pending:
        lifecycle.active(index)
        row = cloudflare.r2_item(index, item.filename)
        if item.status == "delete":
            if row is not None:
                waiting.append(item.pk)
                continue
            if item.remote_id:
                lifecycle.active(index)
                remote = cloudflare.request(
                    index, "GET", cloudflare.item_path(item.remote_id), missing_ok=True
                )
                if remote is not None:
                    waiting.append(item.pk)
                    continue
            confirmed.append(item.pk)
        elif row is None or not verify_receipt(case, item, item.filename, row):
            waiting.append(item.pk)
    if confirmed:
        confirm_removed(items.filter(pk__in=confirmed))
    if waiting:
        items.filter(pk__in=waiting).update(checked_at=timezone.now())
    return SYNC_POLL_SECONDS if waiting else None


def verify_page(index, case, items, state):
    if "scan_at" not in state:
        state.update(scan_at=timezone.now().isoformat(), page=1)
    scan_at = datetime.fromisoformat(state["scan_at"])
    page = state["page"]
    lifecycle.active(index)
    rows, total = cloudflare.inventory_page(index, page)
    if state.setdefault("total", total) != total:
        return wait_for_inventory(state)

    candidates = {}
    for row in rows:
        if row.get("source_id") != cloudflare.source_id(index):
            raise HostedSearchError("search_inventory_unmanaged")
        filename = cloudflare.receipt_filename(index, row.get("key"))
        match = RECEIPT_FILENAME.fullmatch(filename or "")
        if match is None:
            raise HostedSearchError("search_inventory_unmanaged")
        remote_id = row.get("id")
        if not isinstance(remote_id, str):
            raise HostedSearchError("search_response_invalid")
        cloudflare.item_path(remote_id)
        item_id = UUID(hex=match[1])
        if item_id in candidates:
            return wait_for_inventory(state)
        candidates[item_id] = (filename, match, row)

    local = items.select_related("source").in_bulk(candidates)
    for item_id, (filename, match, row) in candidates.items():
        item = local.get(item_id)
        if item is None:
            if not is_signed_receipt(index, match):
                raise HostedSearchError("search_inventory_unmanaged")
            return wait_for_inventory(state)
        if filename != item.filename:
            raise HostedSearchError("search_inventory_unmanaged")
        if item.checked_at and item.checked_at >= scan_at:
            return wait_for_inventory(state)
        if not verify_receipt(case, item, filename, row):
            return wait_for_inventory(state)

    if page * cloudflare.INVENTORY_PAGE_SIZE < total:
        state["page"] += 1
        return 0

    seen = items.filter(checked_at__gte=scan_at)
    if (
        seen.count() != total
        or seen.values("remote_id").distinct().count() != total
        or items.exclude(status__in=("delete", "queued", "recover"))
        .filter(Q(checked_at__isnull=True) | Q(checked_at__lt=scan_at))
        .exists()
    ):
        return wait_for_inventory(state)

    # A complete, unique, stable inventory proves absence in bulk. S3 already
    # acknowledged these exact keys. Keep the source so a restore can reprepare it.
    confirm_removed(items.filter(status="delete", r2_removed=True))
    return None


def confirm_sync(index, case, items, checkpoint):
    state = index.r2_sync
    if timezone.now() - datetime.fromisoformat(state["started_at"]) > SYNC_DEADLINE:
        raise HostedSearchError("search_inventory_changed")

    def authorize():
        lifecycle.active(index)

    if not state.get("job"):
        r2.verify_private(index)
        state["job"] = cloudflare.start_sync(index, state["batch"], authorize)
        return SYNC_POLL_SECONDS
    if "scan_at" not in state and not cloudflare.sync_ended(
        index, state["job"], authorize
    ):
        return SYNC_POLL_SECONDS
    checking_source = bool(checkpoint and checkpoint.page)
    if not checking_source and "scan_at" not in state:
        staged = items.filter(Q(status="poll") | Q(status="delete", r2_removed=True))
        pending = list(
            staged.select_related("source").order_by(
                F("checked_at").asc(nulls_first=True), "pk"
            )[: EXACT_CHECK_LIMIT + 1]
        )
        more = len(pending) > EXACT_CHECK_LIMIT
        if (
            more
            and ceil(items.count() / cloudflare.INVENTORY_PAGE_SIZE) <= staged.count()
        ):
            delay = verify_page(index, case, items, state)
        else:
            delay = verify_small_delta(index, case, items, pending[:EXACT_CHECK_LIMIT])
            if delay is None and more:
                delay = 0
    else:
        delay = verify_page(index, case, items, state)
    if delay is None:
        index.r2_sync = {}
        if checkpoint and checkpoint.page == 2:
            if not items.exclude(status="completed").exists():
                checkpoint.page = None
                checkpoint.rechecked_at = timezone.now()
                checkpoint.save(update_fields=["page", "rechecked_at"])
            else:
                checkpoint.page = 3
                checkpoint.save(update_fields=["page"])
        return 0
    return delay


def advance(index, case, *, refresh_page=None, checkpoint=None):
    from .archive import apply_refresh

    items = HostedSearchItem.objects.filter(source__index=index)
    if index.r2_sync.get("batch"):
        return confirm_sync(index, case, items, checkpoint)

    rechecking = checkpoint is not None and checkpoint.page is not None
    now = timezone.now()
    state = index.r2_sync
    staged_at = state.get("staged_at")
    if (
        not rechecking
        and staged_at
        and now - datetime.fromisoformat(staged_at) >= SYNC_STAGING_WINDOW
    ):
        state.update(batch=uuid4().hex, started_at=now.isoformat())
        return 0

    if lifecycle.prepare_passages(case, lifecycle.sources_with_receipts(index)):
        return 0
    if apply_refresh(index, case, refresh_page):
        return 0
    deletions = items.filter(status="delete", r2_removed=False)
    pending = list(
        deletions.filter(delete_retry_at__isnull=False).order_by("pk")[: r2.BATCH_LIMIT]
    )
    if pending:
        authorize_staging(index)
        r2.delete(index, [item.filename for item in pending])
        items.filter(pk__in=[item.pk for item in pending]).update(r2_removed=True)
        state.setdefault("staged_at", now.isoformat())
        return 0
    # Persist the fence before S3 can see the deletion. A restore after an
    # ambiguous response waits for cleanup and receives a fresh receipt key.
    removing = list(
        deletions.order_by("pk").values_list("pk", flat=True)[: r2.BATCH_LIMIT]
    )
    if removing:
        deletions.filter(pk__in=removing).update(delete_retry_at=now)
        return 0

    ready = ("queued", "recover", "check") if rechecking else ("queued", "recover")
    uploads = list(
        items.filter(status__in=ready)
        .select_related("source")
        .order_by("pk")[:WRITE_PAGE]
    )
    if uploads:
        # Save the intent even when only part of the page succeeds.
        state.setdefault("staged_at", now.isoformat())
        stage_uploads(index, case, uploads)
        return 0
    if lifecycle.prepare_passages(case, HostedSearchSource.objects.filter(index=index)):
        return 0
    if index.phase < len(material.surfaces()):
        lifecycle.discover_sources(index, case)
        return 0
    if rechecking and checkpoint.page == 1:
        audit_source(index, items, checkpoint)
        return 0
    if staged_at or (rechecking and checkpoint.page == 2):
        state.update(batch=uuid4().hex, started_at=now.isoformat())
        return 0
    if (
        rechecking
        and checkpoint.page == 3
        and not items.exclude(status="completed").exists()
    ):
        checkpoint.page = None
        checkpoint.rechecked_at = now
        checkpoint.save(update_fields=["page", "rechecked_at"])
    return None
