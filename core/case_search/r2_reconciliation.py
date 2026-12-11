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
SYNC_CHANGE_LIMIT = 16
EXACT_CHECK_LIMIT = 8
REPAIR_PAGE = 4
REPAIR_DELAYS = (60, 180, 360)
SYNC_POLL_SECONDS = 30
SYNC_STAGING_WINDOW = timedelta(minutes=5)
SYNC_JOB_TIMEOUT = timedelta(minutes=8)
SYNC_JOB_MAX_AGE = timedelta(hours=1)
SYNC_DEADLINE = timedelta(days=1)
ITEM_RETRY_ERRORS = {
    "vectorize_ingestion_timeout",
    "vectorize_upstream_error",
    "hybrid_search_indexing_failed",
}
SOURCE_RETRY_ERROR = "vectorize_rate_limited"


def authorize_staging(index):
    cloudflare.assert_r2_route(index, lambda: lifecycle.active(index), pause=True)
    r2.verify_private(index)
    lifecycle.active(index)


def put_passage(index, file, record_usage):
    lifecycle.active(index)
    r2.put(index, file, usage_callback=record_usage)


def mark_stale(item):
    HostedSearchSource.objects.filter(pk=item.source_id).update(dirty=True, offset=0)
    item.status = "delete"
    item.save(update_fields=["status"])


def stage_uploads(index, case, items):
    authorize_staging(index)
    files = []
    for item in items:
        file = material.current_upload(case, item)
        if file is None:
            mark_stale(item)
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


def reserve_staging(index, operation, keys):
    # Commit the exact keys in this delivery. A worker interrupted during the
    # next delivery can replay only these mutations before opening more slots.
    state = index.r2_sync
    state.setdefault("staged_at", timezone.now().isoformat())
    state["staged"] = state.get("staged", 0) + len(keys)
    state["staging"] = {"operation": operation, "keys": [str(key) for key in keys]}


def apply_staging(index, case, items):
    state = index.r2_sync
    reservation = state["staging"]
    operation, keys = reservation["operation"], reservation["keys"]
    if operation == "put":
        stage_uploads(
            index,
            case,
            items.filter(pk__in=keys, status__in=("queued", "recover", "check"))
            .select_related("source")
            .order_by("pk"),
        )
    else:
        authorize_staging(index)
        if operation == "delete":
            pending = items.filter(pk__in=keys, status="delete", r2_removed=False)
            r2.delete(index, [item.filename for item in pending])
            pending.update(r2_removed=True)
        elif operation == "orphan":
            r2.delete(index, keys)
        else:
            raise HostedSearchError("search_inventory_changed")
    state.pop("staging")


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
        remaining = SYNC_CHANGE_LIMIT - index.r2_sync.get("staged", 0)
        reserve_staging(index, "orphan", obsolete[:remaining])
        return
    checkpoint.r2_cursor = continuation or ""
    checkpoint.page = 1 if continuation else 2
    checkpoint.save(update_fields=["r2_cursor", "page"])


def wait_for_inventory(state):
    # A mutable offset listing may shift while the provider applies the job.
    # Start a fresh scan and use a new timestamp to discard old observations.
    for field in ("scan_at", "page", "total"):
        state.pop(field, None)
    return SYNC_POLL_SECONDS


def indexing_error(row):
    if row.get("status") not in ("error", "skipped"):
        return None
    error = row.get("error")
    if isinstance(error, dict):
        error = error.get("code")
    return error.split(":", 1)[0] if isinstance(error, str) else None


def verify_receipt(case, item, filename, row, state):
    error = indexing_error(row)
    if (
        row.get("next_action") == "DELETE"
        or row.get("status") in ("queued", "running")
        or (
            item.status in ("poll", "check")
            and (error == SOURCE_RETRY_ERROR or error in ITEM_RETRY_ERRORS)
        )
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
        was_pending = item.status in ("poll", "check")
        lifecycle.receipt(item, {**row, "key": filename})
        if was_pending and item.status == "completed":
            state["last_progress"] = item.checked_at.isoformat()
    return True


def confirm_removed(items):
    # Keep the source so an intervening restoration can prepare a fresh key.
    HostedSearchSource.objects.filter(pk__in=items.values("source_id")).update(
        dirty=True, offset=0
    )
    items.delete()


def verify_small_delta(index, case, items, pending, state):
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
        elif row is None or not verify_receipt(case, item, item.filename, row, state):
            waiting.append(item.pk)
    if confirmed:
        confirm_removed(items.filter(pk__in=confirmed))
        state["last_progress"] = timezone.now().isoformat()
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
        if not verify_receipt(case, item, filename, row, state):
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


def wait_for_repair_progress(state, now):
    last_activity = max(
        datetime.fromisoformat(state["repair_at"]),
        datetime.fromisoformat(state.get("last_progress", state["started_at"])),
    )
    if now - last_activity < SYNC_JOB_TIMEOUT:
        return SYNC_POLL_SECONDS
    raise HostedSearchError("search_inventory_changed")


def repair_receipts(index, case, items, state, authorize):
    """Retry scoped changes after a source job has had time to settle."""
    now = timezone.now()
    retry_at = datetime.fromisoformat(state["repair_at"])
    if retry_at > now:
        return SYNC_POLL_SECONDS
    attempt = state.get("repair_attempt", 0)
    if attempt >= len(REPAIR_DELAYS):
        return wait_for_repair_progress(state, now)
    pending = items.filter(Q(status="poll") | Q(status="delete", r2_removed=True))
    if cursor := state.get("repair_cursor"):
        pending = pending.filter(pk__gt=cursor)
    page = list(pending.select_related("source").order_by("pk")[: REPAIR_PAGE + 1])
    job_ended = datetime.fromisoformat(
        state.get("job_ended_at", state.get("job_at", state["started_at"]))
    )
    cloudflare.assert_r2_route(index, authorize)
    r2.verify_private(index)
    for item in page[:REPAIR_PAGE]:
        authorize()
        if item.status == "poll" and material.current_upload(case, item) is None:
            mark_stale(item)
            state["repair_cursor"] = str(item.pk)
            continue
        row = cloudflare.r2_item(index, item.filename)
        if row is None and item.status == "delete" and item.remote_id:
            authorize()
            row = cloudflare.request(
                index, "GET", cloudflare.item_path(item.remote_id), missing_ok=True
            )
            if row is not None and (
                not isinstance(row, dict) or row.get("id") != item.remote_id
            ):
                raise HostedSearchError("search_response_invalid")
        if row is not None:
            if row.get("key") != r2.key(index, item.filename) or (
                row.get("source_id") != cloudflare.source_id(index)
            ):
                raise HostedSearchError("search_inventory_unmanaged")
            error = indexing_error(row)
            if item.status == "delete":
                if not r2.object_missing(index, item.filename):
                    raise HostedSearchError("search_inventory_changed")
                authorize()
                cloudflare.request(
                    index, "DELETE", cloudflare.item_path(row["id"]), missing_ok=True
                )
                state["resync_needed"] = True
            elif error == SOURCE_RETRY_ERROR:
                state["resync_needed"] = True
            elif error in ITEM_RETRY_ERRORS or (
                row.get("status") in ("queued", "running")
                and now - max(item.attempt_started_at or job_ended, job_ended)
                >= SYNC_JOB_TIMEOUT
            ):
                authorize()
                cloudflare.request(
                    index,
                    "PATCH",
                    cloudflare.item_path(row["id"]),
                    payload={"next_action": "INDEX"},
                )
                state["repair_submitted"] = True
                item.attempt_started_at = now
                item.save(update_fields=["attempt_started_at"])
        elif item.status == "poll":
            state["resync_needed"] = True
        state["repair_cursor"] = str(item.pk)
    if len(page) > REPAIR_PAGE:
        return SYNC_POLL_SECONDS
    state.pop("repair_cursor", None)
    resync = state.pop("resync_needed", False)
    submitted = state.pop("repair_submitted", False)
    if not (resync or submitted):
        return wait_for_repair_progress(state, now)
    state["repair_attempt"] = attempt + 1
    retry_at = (now + timedelta(seconds=REPAIR_DELAYS[attempt])).isoformat()
    if resync:
        # Keep the same staged keys and deadline across replacement jobs.
        for field in (
            "job",
            "job_at",
            "job_ended_at",
            "job_seen_at",
            "job_scan_cursor",
            "cancel_at",
            "cancel_attempt",
            "repair_at",
        ):
            state.pop(field, None)
        wait_for_inventory(state)
        state.update(batch=uuid4().hex, source_retry_at=retry_at)
    else:
        state["repair_at"] = retry_at
    return SYNC_POLL_SECONDS


def sync_stalled(state, now, job_at, provider_seen):
    seen = (
        datetime.fromisoformat(state["job_seen_at"])
        if "job_seen_at" in state
        else job_at
    )
    if provider_seen is not None and seen < provider_seen <= now:
        seen = provider_seen
        state["job_seen_at"] = seen.isoformat()
    progress = datetime.fromisoformat(state.get("last_progress", state["started_at"]))
    return (
        now - max(seen, progress) >= SYNC_JOB_TIMEOUT
        or now - job_at >= SYNC_JOB_MAX_AGE
    )


def cancel_stalled_sync(index, case, items, state, authorize, now, provider_seen):
    job_at = datetime.fromisoformat(state.get("job_at", state["started_at"]))
    if not sync_stalled(state, now, job_at, provider_seen):
        state.pop("job_scan_cursor", None)
        return
    if (resume := state.get("cancel_at")) and now < datetime.fromisoformat(resume):
        return
    if now - job_at < SYNC_JOB_MAX_AGE:
        # Some job responses lack a recent heartbeat. Check only the staged
        # uploads for verified progress. Deletion still requires a terminal job.
        pending = items.filter(status="poll").select_related("source").order_by("pk")
        if cursor := state.get("job_scan_cursor"):
            pending = pending.filter(pk__gt=cursor)
        page = list(pending[: SYNC_CHANGE_LIMIT + 1])
        for item in page[:SYNC_CHANGE_LIMIT]:
            authorize()
            row = cloudflare.r2_item(index, item.filename)
            if row is not None and row.get("status") == "completed":
                verify_receipt(case, item, item.filename, row, state)
        if not sync_stalled(state, timezone.now(), job_at, None):
            state.pop("job_scan_cursor", None)
            return
        if len(page) > SYNC_CHANGE_LIMIT:
            # Older checkpoints can contain a larger staged batch.
            state["job_scan_cursor"] = str(page[SYNC_CHANGE_LIMIT - 1].pk)
            return
    state.pop("job_scan_cursor", None)

    cloudflare.assert_r2_route(index, authorize)
    ended, seen = cloudflare.sync_status(index, state["job"], state["batch"], authorize)
    now = timezone.now()
    if ended or not sync_stalled(state, now, job_at, seen):
        return
    attempt = state.get("cancel_attempt", 0)
    if attempt >= len(REPAIR_DELAYS):
        raise HostedSearchError("search_inventory_changed")
    authorize()
    try:
        cloudflare.request(
            index,
            "PATCH",
            cloudflare.job_path(state["job"]),
            payload={"action": "cancel"},
        )
    except HostedSearchError as error:
        if error.code != "search_unavailable":
            raise
        # A timeout can follow an accepted cancel. Read the same job again.
    state["cancel_attempt"] = attempt + 1
    state["cancel_at"] = (now + timedelta(seconds=REPAIR_DELAYS[attempt])).isoformat()


def confirm_sync(index, case, items, checkpoint):
    state = index.r2_sync
    if timezone.now() - datetime.fromisoformat(state["started_at"]) > SYNC_DEADLINE:
        raise HostedSearchError("search_inventory_changed")

    def authorize():
        lifecycle.active(index)

    if not state.get("job"):
        if (
            resume := state.get("source_retry_at")
        ) and timezone.now() < datetime.fromisoformat(resume):
            return SYNC_POLL_SECONDS
        r2.verify_private(index)
        state["job"] = cloudflare.start_sync(index, state["batch"], authorize)
        state["job_at"] = timezone.now().isoformat()
        state.pop("source_retry_at", None)
        return SYNC_POLL_SECONDS
    if "repair_at" not in state:
        ended, seen = cloudflare.sync_status(
            index, state["job"], state["batch"], authorize
        )
        now = timezone.now()
        if not ended:
            cancel_stalled_sync(index, case, items, state, authorize, now, seen)
            return SYNC_POLL_SECONDS
        state["job_ended_at"] = now.isoformat()
        state["repair_at"] = (now + timedelta(seconds=REPAIR_DELAYS[0])).isoformat()
    if state.get("repair_cursor"):
        return repair_receipts(index, case, items, state, authorize)
    checking_source = bool(checkpoint and checkpoint.page == 2)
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
            and "staged" not in state
            and ceil(items.count() / cloudflare.INVENTORY_PAGE_SIZE) <= staged.count()
        ):
            delay = verify_page(index, case, items, state)
        else:
            delay = verify_small_delta(
                index, case, items, pending[:EXACT_CHECK_LIMIT], state
            )
            if delay is None and more:
                delay = 0
    else:
        delay = verify_page(index, case, items, state)
    if delay is None:
        # Cloudflare may resume a paused instance when starting a manual job.
        cloudflare.assert_r2_route(index, authorize, pause=True)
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
    if delay == SYNC_POLL_SECONDS:
        return repair_receipts(index, case, items, state, authorize)
    return delay


def advance(index, case, *, refresh_page=None, checkpoint=None):
    from .archive import apply_refresh

    items = HostedSearchItem.objects.filter(source__index=index)
    if index.r2_sync.get("batch"):
        return confirm_sync(index, case, items, checkpoint)

    rechecking = checkpoint is not None and checkpoint.page is not None
    now = timezone.now()
    state = index.r2_sync
    if state.get("staging"):
        apply_staging(index, case, items)
        return 0
    staged_at = state.get("staged_at")
    remaining = SYNC_CHANGE_LIMIT - state.get("staged", 0)
    if staged_at and (
        remaining <= 0
        or "staged" not in state
        or (checkpoint is not None and checkpoint.page == 0)
        or (
            not rechecking
            and now - datetime.fromisoformat(staged_at) >= SYNC_STAGING_WINDOW
        )
    ):
        state.update(batch=uuid4().hex, started_at=now.isoformat())
        return 0

    if lifecycle.prepare_passages(case, lifecycle.sources_with_receipts(index)):
        return 0
    if apply_refresh(index, case, refresh_page):
        return 0
    deletions = items.filter(status="delete", r2_removed=False)
    # Persist the fence before S3 can see the deletion. A restore after an
    # ambiguous response waits for cleanup and receives a fresh receipt key.
    removing = list(
        deletions.order_by(F("delete_retry_at").asc(nulls_last=True), "pk").values_list(
            "pk", flat=True
        )[:remaining]
    )
    if removing:
        deletions.filter(pk__in=removing, delete_retry_at__isnull=True).update(
            delete_retry_at=now
        )
        reserve_staging(index, "delete", removing)
        return 0

    ready = ("queued", "recover", "check") if rechecking else ("queued", "recover")
    uploads = list(
        items.filter(status__in=ready)
        .order_by("pk")
        .values_list("pk", flat=True)[:remaining]
    )
    if uploads:
        reserve_staging(index, "put", uploads)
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
