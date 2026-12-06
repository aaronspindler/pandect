"""Compare one page of the private instance with current, case-scoped receipts."""

import re

from django.utils import timezone

from core.models import HostedSearchItem, HostedSearchSource

from . import cloudflare, lifecycle, material
from .cloudflare import HostedSearchError


def restart_inventory(checkpoint):
    checkpoint.page = 1
    if not checkpoint.pending_delete_id:
        checkpoint.repair_item = None
    checkpoint.save(update_fields=["page", "repair_item"])


def restart(index, checkpoint):
    items = HostedSearchItem.objects.filter(source__index=index)
    # An interrupted upload may have reached the provider before its receipt committed.
    items.filter(status="queued").update(status="recover")
    items.filter(status="error", remote_id="").update(
        status="recover", attempt_started_at=None
    )
    items.filter(status="error").update(status="queued", attempt_started_at=None)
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
    if (
        row.get("source_id", "") not in ("builtin", None)
        or not isinstance(row.get("key"), str)
        or not re.fullmatch(r"[0-9a-f]{32}\.txt", row["key"])
    ):
        # External connectors can recreate items, and non-Pandect files have
        # no receipt identity. Neither can safely be removed as a lost receipt.
        raise HostedSearchError("search_inventory_unmanaged")
    return row["key"][:-4]


def remove_obsolete(case, index, items, checkpoint):
    remote_id = checkpoint.pending_delete_id
    path = cloudflare.item_path(remote_id)
    lifecycle.active(index)
    row = cloudflare.request(index, "GET", path, missing_ok=True)
    if row is None:
        return True
    key = receipt_key(row)
    if row["id"] != remote_id or (
        checkpoint.repair_item and key != checkpoint.repair_item.hex
    ):
        raise HostedSearchError("search_inventory_changed")
    if item := items.filter(pk=key).first():
        if item.pk != checkpoint.repair_item:
            raise HostedSearchError("search_inventory_changed")
        if (
            row.get("next_action") != "DELETE"
            and row.get("status") == "completed"
            and material.matches_passage(case, item, row)
        ):
            return False
    if row.get("next_action") != "DELETE":
        lifecycle.active(index)
        cloudflare.request(index, "DELETE", path, missing_ok=True)
    lifecycle.active(index)
    if cloudflare.request(index, "GET", path, missing_ok=True) is not None:
        raise HostedSearchError("search_cleanup_pending")
    return True


def queue_repair(checkpoint, item):
    item.status, item.attempt_started_at = "queued", None
    item.save(update_fields=["status", "attempt_started_at"])
    checkpoint.repair_item = item.pk
    checkpoint.save(update_fields=["repair_item", "pending_delete_id"])


def confirm_repair(case, index, item):
    lifecycle.active(index)
    row = cloudflare.request(
        index, "GET", cloudflare.item_path(item.remote_id), missing_ok=True
    )
    if (
        row is None
        or receipt_key(row) != item.pk.hex
        or row["id"] != item.remote_id
        or row.get("status") != "completed"
        or row.get("next_action") == "DELETE"
        or not material.matches_passage(case, item, row)
    ):
        raise HostedSearchError("search_inventory_changed")
    lifecycle.receipt(item, row)


def compare_page(case, index, checkpoint, items):
    items = items.select_related("source")
    repaired = checkpoint.repair_item
    replacement = items.filter(pk=repaired).first() if repaired else None
    if checkpoint.pending_delete_id:
        removed = remove_obsolete(case, index, items, checkpoint)
        if replacement:
            checkpoint.pending_delete_id = ""
            if removed:
                queue_repair(checkpoint, replacement)
                return False
    elif replacement:
        confirm_repair(case, index, replacement)
    lifecycle.active(index)
    rows, total = cloudflare.inventory_page(index, checkpoint.page)
    keys = [receipt_key(row) for row in rows]
    if len(set(keys)) != len(keys) or len({row["id"] for row in rows}) != len(rows):
        raise HostedSearchError("search_response_invalid")
    if checkpoint.pending_delete_id and any(
        row["id"] == checkpoint.pending_delete_id for row in rows
    ):
        raise HostedSearchError("search_cleanup_pending")
    checkpoint.pending_delete_id = ""
    checkpoint.repair_item = None
    by_key = {item.pk.hex: item for item in items.filter(pk__in=keys)}
    for key, row in zip(keys, rows, strict=True):
        if key not in by_key:
            # Commit the exact ID before deletion. A timeout or crash can only
            # retry this item in this private instance. Reread the shifted page.
            checkpoint.pending_delete_id = row["id"]
            checkpoint.save(update_fields=["pending_delete_id", "repair_item"])
            return False

    if checkpoint.page == 1:
        # Include receipts prepared/uploaded during local reconciliation.
        items.filter(status="completed").update(status="check")
    for key, row in zip(keys, rows, strict=True):
        if row.get("next_action") == "DELETE":
            raise HostedSearchError("search_inventory_changed")
        item = by_key[key]
        if row.get("status") == "completed" and not material.matches_passage(
            case, item, row
        ):
            if item.pk == repaired:
                raise HostedSearchError("search_inventory_changed")
            # Cloudflare rejects duplicate upload keys. Retain the immutable
            # local receipt and replace the old remote file only after its 404.
            checkpoint.pending_delete_id = row["id"]
            checkpoint.repair_item = item.pk
            checkpoint.save(update_fields=["pending_delete_id", "repair_item"])
            return False
        lifecycle.receipt(item, row)
    if any(row.get("status") in ("queued", "running") for row in rows):
        # Revisit the page after ordinary polling, once indexed metadata exists.
        checkpoint.save()
        return False
    if checkpoint.page * cloudflare.INVENTORY_PAGE_SIZE < total:
        checkpoint.page += 1
    else:
        # Pagination alone cannot prove absence. Confirm omissions by ID/key
        # before restoring anything, and reject a listing that skipped a live
        # item even if the provider's total happens to match our receipt count.
        if item := items.filter(status="check").order_by("pk").first():
            lifecycle.active(index)
            if (
                item.remote_id
                and cloudflare.request(
                    index, "GET", cloudflare.item_path(item.remote_id), missing_ok=True
                )
                is not None
            ):
                raise HostedSearchError("search_inventory_changed")
            lifecycle.active(index)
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
    checkpoint.save()
    return checkpoint.page is None
