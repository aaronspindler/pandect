"""Compare one page of the private instance with current, case-scoped receipts."""

from django.db.models import Q
from django.utils import timezone

from core.models import HostedSearchItem, HostedSearchSource

from . import cloudflare, lifecycle, material
from .cloudflare import HostedSearchError
from .policy import active_case
from .receipt_keys import RECEIPT_FILENAME, is_signed_receipt


def restart_inventory(checkpoint):
    checkpoint.page = 1
    if not checkpoint.pending_delete_id:
        checkpoint.repair_item = None
    checkpoint.save(update_fields=["page", "repair_item"])


def reset_failures(items):
    errors = items.filter(status="error")
    errors.filter(Q(remote_id="") | Q(upload_failures__gt=0)).update(
        status="recover",
        attempt_started_at=None,
        upload_failures=0,
        upload_retry_at=None,
    )
    return errors.update(status="repair", attempt_started_at=None)


def restart(index, checkpoint):
    items = HostedSearchItem.objects.filter(source__index=index)
    # An interrupted upload may have reached the provider before its receipt committed.
    reset_failures(items)
    items.filter(status__in=("queued", "recover")).update(
        status="recover", upload_retry_at=None, upload_failures=0
    )
    items.filter(status="completed").update(status="check")
    lifecycle.reset_delete_retries(items)
    HostedSearchSource.objects.filter(index=index).update(dirty=True, offset=0)
    index.provisioned = False
    index.phase, index.cursor, index.failures, index.error_code = 0, None, 0, ""
    restart_inventory(checkpoint)


def receipt_key(row):
    if not isinstance(row, dict) or not isinstance(row.get("id"), str):
        raise HostedSearchError("search_response_invalid")
    cloudflare.item_path(row["id"])
    key = row.get("key")
    if row.get("source_id", "") not in ("builtin", None) or not isinstance(key, str):
        raise HostedSearchError("search_inventory_unmanaged")
    match = RECEIPT_FILENAME.fullmatch(key)
    if match is None:
        raise HostedSearchError("search_inventory_unmanaged")
    return match


def stage_removal(checkpoint, row, item=None):
    checkpoint.pending_delete_id = row["id"]
    checkpoint.pending_delete_key = row["key"]
    checkpoint.repair_item = item.pk if item else None
    checkpoint.save(
        update_fields=["pending_delete_id", "pending_delete_key", "repair_item"]
    )


def remove_obsolete(case, index, items, checkpoint):
    remote_id = checkpoint.pending_delete_id
    path = cloudflare.item_path(remote_id)
    active_case(index)
    row = cloudflare.request(index, "GET", path, missing_ok=True)
    if row is None:
        return True
    match = receipt_key(row)
    if row["id"] != remote_id or row["key"] != checkpoint.pending_delete_key:
        raise HostedSearchError("search_inventory_changed")
    if match[2] and row.get("source_id") != "builtin":
        raise HostedSearchError("search_inventory_unmanaged")
    if item := items.filter(pk=match[1]).first():
        if (
            item.pk != checkpoint.repair_item
            or item.filename != row["key"]
            or (item.remote_id and item.remote_id != remote_id)
        ):
            raise HostedSearchError("search_inventory_changed")
        if not item.remote_id:
            lifecycle.verify_remote_content(index, item, remote_id)
        if (
            row.get("next_action") != "DELETE"
            and row.get("status") == "completed"
            and lifecycle.usable_chunks(row)
            and material.matches_passage(case, item, row)
        ):
            return False
    elif not (checkpoint.repair_item or is_signed_receipt(index, match)):
        raise HostedSearchError("search_inventory_unmanaged")
    if row.get("next_action") != "DELETE":
        active_case(index)
        cloudflare.request(index, "DELETE", path, missing_ok=True)
    active_case(index)
    if cloudflare.request(index, "GET", path, missing_ok=True) is not None:
        raise HostedSearchError("search_cleanup_pending")
    return True


def queue_repair(checkpoint, item):
    item.status, item.attempt_started_at, item.remote_id = "queued", None, ""
    item.save(update_fields=["status", "attempt_started_at", "remote_id"])
    checkpoint.repair_item = item.pk
    checkpoint.save(
        update_fields=["repair_item", "pending_delete_id", "pending_delete_key"]
    )


def confirm_repair(case, index, item):
    active_case(index)
    row = cloudflare.request(
        index, "GET", cloudflare.item_path(item.remote_id), missing_ok=True
    )
    if (
        row is None
        or receipt_key(row)[1] != item.pk.hex
        or row["key"] != item.filename
        or row["id"] != item.remote_id
        or row.get("status") != "completed"
        or row.get("next_action") == "DELETE"
        or not material.matches_passage(case, item, row)
    ):
        raise HostedSearchError("search_inventory_changed")
    lifecycle.receipt(index, item, row)


def compare_page(case, index, checkpoint, items):
    items = items.select_related("source")
    repaired = checkpoint.repair_item
    replacement = items.filter(pk=repaired).first() if repaired else None
    if checkpoint.pending_delete_id and not checkpoint.pending_delete_key:
        # Older deliveries pinned only the remote ID. Reclassify it from the
        # inventory before considering any deletion on the upgraded worker.
        checkpoint.page = 1
        checkpoint.pending_delete_id = ""
        checkpoint.repair_item = None
        checkpoint.save(update_fields=["page", "pending_delete_id", "repair_item"])
        return False
    if replacement and replacement.status == "delete":
        # Leave an obsolete receipt with the ordinary bounded deletion path.
        checkpoint.pending_delete_id = ""
        checkpoint.pending_delete_key = ""
    if checkpoint.pending_delete_id:
        removed = remove_obsolete(case, index, items, checkpoint)
        if replacement:
            checkpoint.pending_delete_id = ""
            checkpoint.pending_delete_key = ""
            if removed:
                queue_repair(checkpoint, replacement)
                return False
    elif replacement and replacement.status not in ("delete", "error"):
        confirm_repair(case, index, replacement)
    active_case(index)
    rows, total = cloudflare.inventory_page(index, checkpoint.page)
    matches = [receipt_key(row) for row in rows]
    keys = [match[1] for match in matches]
    if len(set(keys)) != len(keys) or len({row["id"] for row in rows}) != len(rows):
        raise HostedSearchError("search_response_invalid")
    if checkpoint.pending_delete_id and any(
        row["id"] == checkpoint.pending_delete_id for row in rows
    ):
        raise HostedSearchError("search_cleanup_pending")
    checkpoint.pending_delete_id = ""
    checkpoint.pending_delete_key = ""
    checkpoint.repair_item = None
    by_key = {item.pk.hex: item for item in items.filter(pk__in=keys)}
    for match, row in zip(matches, rows, strict=True):
        item = by_key.get(match[1])
        if item and item.remote_id and item.remote_id != row["id"]:
            raise HostedSearchError("search_inventory_changed")
        if item is None or item.filename != row["key"]:
            if not is_signed_receipt(index, match):
                raise HostedSearchError("search_inventory_unmanaged")
            # Commit the exact ID and filename before deletion. Reread the
            # shifted inventory page after a confirmed removal.
            if item is not None:
                raise HostedSearchError("search_inventory_changed")
            stage_removal(checkpoint, row)
            return False

    if checkpoint.page == 1:
        # Include receipts prepared/uploaded during local reconciliation.
        items.filter(status="completed").update(status="check")
    waiting = False
    for key, row in zip(keys, rows, strict=True):
        item = by_key[key]
        if item.status in ("delete", "error"):
            # The local delivery has already exhausted its attempts. Leave its
            # failure in place while checking other receipts and removing orphans.
            continue
        if row.get("next_action") == "DELETE":
            raise HostedSearchError("search_inventory_changed")
        retry_failed = item.status == "repair" and (
            row.get("status") in ("error", "outdated", "skipped")
            or (row.get("status") == "completed" and not lifecycle.usable_chunks(row))
        )
        if retry_failed or (
            row.get("status") == "completed"
            and not material.matches_passage(case, item, row)
        ):
            if item.pk == repaired:
                raise HostedSearchError("search_inventory_changed")
            # Cloudflare rejects duplicate upload keys. Retain the immutable
            # local receipt and replace the old remote file only after its 404.
            stage_removal(checkpoint, row, item)
            return False
        lifecycle.receipt(index, item, row)
        waiting = waiting or item.status == "poll"
    if waiting:
        # Revisit the page after ordinary polling, once indexed metadata exists.
        checkpoint.save()
        return False
    if checkpoint.page * cloudflare.INVENTORY_PAGE_SIZE < total:
        checkpoint.page += 1
    else:
        # Pagination alone cannot prove absence. Confirm omissions by ID/key
        # before restoring anything, and reject a listing that skipped a live
        # item even if the provider's total happens to match our receipt count.
        if item := items.filter(status__in=("check", "repair")).order_by("pk").first():
            active_case(index)
            if (
                item.remote_id
                and cloudflare.request(
                    index, "GET", cloudflare.item_path(item.remote_id), missing_ok=True
                )
                is not None
            ):
                raise HostedSearchError("search_inventory_changed")
            active_case(index)
            if lifecycle.remote_item(index, item):
                raise HostedSearchError("search_inventory_changed")
            if item.pk == repaired:
                raise HostedSearchError("search_inventory_changed")
            queue_repair(checkpoint, item)
            return False
        if not items.exclude(status="completed").exists():
            if items.count() != total:
                raise HostedSearchError("search_inventory_changed")
            checkpoint.page = None
            checkpoint.rechecked_at = timezone.now()
        # A full scan can finish with individual receipt failures. Keep the
        # checkpoint and last successful timestamp while reporting the failures.
        checkpoint.save()
        return True
    checkpoint.save()
    return False
