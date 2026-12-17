"""Search notices for collection, search and processing views."""

NOTICES = {
    "search_disabled": "External services are off for this case or installation.",
    "search_configuration": "Cloudflare AI Search needs an operator configuration.",
    "search_preparing": "Cloudflare is indexing this case. More passages may follow.",
    "search_deadline": "Related search timed out. Try again.",
    "search_unavailable": "Cloudflare AI Search is unavailable. Try again later.",
    "search_original_missing": (
        "Search coverage is incomplete. An original file is missing."
    ),
    "search_storage_unavailable": (
        "Search coverage is incomplete. Check access to original files and retry."
    ),
    "search_quota": (
        "Cloudflare search has reached a plan limit. Check capacity before retrying."
    ),
    "search_rate_limit": "Cloudflare AI Search is busy. Try again shortly.",
    "search_view_budget": "Search has reached its request limit. Try again shortly.",
    "search_refresh_timeout": "Search refresh took too long. Review Processing.",
    "search_instance_private": "The private search instance settings need review.",
    "search_response_invalid": "Cloudflare returned an unreadable search response.",
    "search_inventory_limit": "This index exceeds Cloudflare’s inventory page limit.",
    "search_inventory_changed": (
        "Cloudflare’s inventory changed during verification. "
        "Resume indexing to verify it again."
    ),
    "search_inventory_unmanaged": (
        "Pandect could not verify ownership of a file or data source in the private "
        "index. Review it in Cloudflare before resuming."
    ),
    "search_cleanup_pending": "Cloudflare has yet to confirm passage removal.",
    "search_item_failed": "Cloudflare could not index some passages. See Processing.",
    "search_delete_failed": "Cloudflare could not remove all passages.",
}


def search_notice(code):
    return NOTICES.get(code, NOTICES["search_unavailable"])


def coverage_notice(index):
    if index.get("coverage_incomplete"):
        return "The case coverage check did not finish."
    if index.get("reason"):
        return index["reason"]
    counts = index.get("coverage", {})
    gaps = [
        f"{counts[key]:,} {label}"
        for key, label in (
            ("pending", "pending"),
            ("partial", "partially indexed or under recheck"),
            ("omitted", "omitted"),
            ("unavailable", "unavailable since indexing"),
        )
        if counts.get(key)
    ]
    if gaps:
        return "Case sources · " + " · ".join(gaps) + "."
    return index.get("label", "") if index["status"] != "ready" else ""
