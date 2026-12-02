"""Page HTML message and attachment outcomes from the verified source."""

from phone.analysis.deterministic.imessage import OUTSIDE_DATE_RANGE, iter_import_rows


def report_items(source, parameters, *, mode, publication):
    missing = set(publication.get("missing_image_paths", ()))
    retained_archived = set(publication.get("retained_archived_rows", ()))
    for item in iter_import_rows(source, parameters):
        values = item["values"]
        reason = values.get("unresolved_reason")
        parts = values["attachments"]
        unavailable = [
            part
            for part in parts
            if reason != OUTSIDE_DATE_RANGE
            and (not part["path"] or (not reason and part["path"] in missing))
        ]
        if mode == "unavailable":
            for part in unavailable:
                yield {
                    "source_row": values["source_row"],
                    "timestamp": values["raw_timestamp"],
                    "attachment": part,
                }
            continue
        if (
            not reason
            and not item["text"]
            and parts
            and len(unavailable) == len(parts)
            and values["source_row"] not in retained_archived
        ):
            values["unresolved_reason"] = "No referenced attachment file was supplied."
        if mode == "excluded" and not values.get("unresolved_reason"):
            continue
        item["unavailable_images"] = unavailable
        yield item


def read_html_report_page(source, parameters, page, *, mode, publication):
    """Exhaust the iterator to verify the source checksum and interpretation."""
    first = (page.number - 1) * page.paginator.per_page
    last = first + page.paginator.per_page
    selected = []
    total = 0
    for item in report_items(source, parameters, mode=mode, publication=publication):
        if first <= total < last:
            selected.append(item)
        total += 1
    return selected, total
