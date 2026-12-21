"""Readable measurements and source examples; full technical data stays retained."""

import re
from itertools import groupby

from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware

from core.analysis.measurement_values import (
    EXAMPLE_FIELDS,
    MAX_DEPTH,
    REFERENCE_FIELDS,
    REFERENCE_KEYS,
    REFERENCE_VALUES,
    UUID,
    ValuePages,
    measurement_key,
    measurement_names,
)

REPORTED_PARTICIPANT = re.compile(
    r"\b(?P<article>the\s+)?(?P<prefix>reported\s+(?P<role>sender|recipient)\s+)"
    r"\*{0,2}(?P<id>" + UUID.pattern + r")\*{0,2}",
    re.I,
)


def participant_names(sources):
    """Use only explicit participants of already validated communication sources."""
    names = {}
    for source in sources:
        if source.kind not in {"text-message", "phone-call", "facetime"}:
            continue
        for role in ("sender", "recipient"):
            person = getattr(source.item, role)
            if person is not None and person.case_id == source.item.case_id:
                names[(role, str(person.pk))] = str(person)
    return names


def participant_text(text, names, *, operation):
    """Display explicit reported-participant references without rewriting results."""
    if operation == "message_leads":
        # The preview is a quotation from a message, including any literal IDs.
        return text

    def display(match):
        role = match["role"].lower()
        name = names.get((role, match["id"].lower()))
        if name is None:
            return match[0]
        if role == "sender" and operation in {"content_events", "session_summaries"}:
            return name
        return (match["article"] or "") + match["prefix"] + name

    return REPORTED_PARTICIPANT.sub(display, text)


def measurement_timestamp(key, value):
    """Interpret structured time fields, preserving quoted and raw source values."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    if not (
        "(utc" in key
        or key.endswith(("_at", "_time", "_observed", "_as_of"))
        or key
        in {
            "period_a_start",
            "period_a_end",
            "period_b_start",
            "period_b_end",
            "first_usable_observation",
            "last_usable_observation",
            "last_usable_observation_before_gap",
            "first_usable_observation_after_gap",
            "window_start_(inclusive)",
            "window_end_(exclusive)",
        }
    ):
        return None
    try:
        stamp = parse_datetime(value)
    except ValueError:
        return None
    return stamp if stamp is not None and is_aware(stamp) else None


def label(value):
    labels = {
        "group_a": "First sample",
        "group_b": "Second sample",
        "difference_b_minus_a": "Second minus first",
        "sender_id": "Reported sender",
        "recipient_id": "Reported recipient",
        "person_id": "Person",
        "vehicle_id": "Vehicle",
        "occurred_at": "Reported event time",
        "counts_by_sender_id": "Counts by reported sender",
        "source_measurement": "Sample measurement",
        "usable_source_words": "Usable words",
        "native_message_id": "Native message ID",
        "native_thread_id": "Native thread ID",
        "reply_to_id": "Native reply reference",
    }
    normalized = str(value).lower().replace(" ", "_")
    if normalized in labels:
        return labels[normalized]
    value = str(value).replace("_", " ")
    return value[:1].upper() + value[1:]


def measurement_formatter(data, *, case, sources=(), query=None):
    source_map = {str(source.id): source for source in sources}
    names, exports = measurement_names(data, case=case, sources=sources, query=query)

    def scalar(value, *, reference=False, native_thread=False):
        if value is None:
            return "Unknown"
        if isinstance(value, bool):
            return "Yes" if value else "No"
        if native_thread and isinstance(value, str):
            document_id, separator, thread_id = value.partition(":")
            if separator and UUID.fullmatch(document_id):
                export = exports.get(document_id, "Unavailable export")
                return f"{export} · Thread {thread_id}"
        return names.get(str(value), str(value)) if reference else str(value)

    def render(values, *, duplicate_text=""):
        pages = ValuePages(values, query)

        def rows(
            mapping, depth=0, reference_keys=False, reference_values=False, path=()
        ):
            result = []
            mapping_page, mapping_links = pages.page(list(mapping.items()), path)
            for key, value in mapping_page:
                normalized = measurement_key(key)
                if normalized is None:
                    continue
                if normalized == "text" and value == duplicate_text:
                    continue
                reference = reference_values or normalized in REFERENCE_FIELDS
                display_key = names.get(str(key), key) if reference_keys else key
                row = {"label": label(display_key)}
                row["display_label"] = (
                    row["label"].replace(" (UTC)", "").replace("UTC, ", "")
                )
                if depth >= MAX_DEPTH:
                    row["text"] = "See the downloaded result for the complete detail."
                elif isinstance(value, dict):
                    row["children"] = rows(
                        value,
                        depth + 1,
                        reference_keys=normalized in REFERENCE_KEYS,
                        reference_values=normalized in REFERENCE_VALUES,
                        path=(*path, key),
                    )
                elif isinstance(value, list):
                    entries, links = pages.page(value, (*path, key))
                    if entries.has_other_pages():
                        row["pagination"] = links
                    if not value:
                        row["text"] = "None observed"
                    elif all(not isinstance(entry, (dict, list)) for entry in value):
                        row["text"] = ", ".join(
                            scalar(
                                entry,
                                reference=reference,
                                native_thread=normalized == "native_thread_references",
                            )
                            for entry in entries
                        )
                    else:
                        row["examples"] = []
                        for index, entry in enumerate(
                            entries, start=entries.start_index()
                        ):
                            if not isinstance(entry, dict):
                                row["examples"].append({"text": scalar(entry)})
                                continue
                            source = source_map.get(str(entry.get("source_id", "")))
                            example = {
                                "quote": entry.get("excerpt") or entry.get("text"),
                                "children": rows(
                                    {
                                        k: v
                                        for k, v in entry.items()
                                        if k not in EXAMPLE_FIELDS
                                    },
                                    depth + 1,
                                    path=(*path, key, index),
                                ),
                            }
                            if source:
                                example |= {
                                    "source_label": source.item.title,
                                    "url": source.url,
                                }
                                if "start" in entry and "end" in entry:
                                    example["position"] = (
                                        "Character offsets "
                                        f"{entry['start']}–{entry['end']}"
                                    )
                            row["examples"].append(example)
                else:
                    row["text"] = scalar(value, reference=reference)
                    row["timestamp"] = measurement_timestamp(normalized, value)
                if row.get("children") == []:
                    row["text"] = "No additional recorded values"
                result.append(row)
            if mapping_page.has_other_pages():
                result.append(
                    {
                        "label": "Value pages",
                        "pagination": mapping_links,
                    }
                )
            return result

        return rows(values)

    return render


def group_by_source(items):
    """Share a source heading only between adjacent findings in review order."""
    groups = []
    for _, group in groupby(
        items, key=lambda item: (item["sources"] or [{}])[0].get("id")
    ):
        rows = list(group)
        groups.append({"source": (rows[0]["sources"] or [{}])[0], "items": rows})
    return groups


def prioritize_measurements(item, *labels):
    """Promote available fields in task order and keep the rest inspectable."""
    if not labels:
        return
    measurements = item["measurements"]
    primary = [row for key in labels for row in measurements if row["label"] == key]
    if primary:
        item.setdefault("primary_measurements", []).extend(primary)
        item["measurements"] = [
            row for row in measurements if row["label"] not in labels
        ]


def table_rows(items, columns):
    """Reports use an explicit list of retained keys in each column."""
    displayed = {key for _, keys in columns for key in keys}
    for item in items:
        measurements = {row["label"]: row for row in item["measurements"]}
        item["cells"] = [
            [measurements[key] for key in keys if key in measurements]
            for _, keys in columns
        ]
        item["measurements"] = [
            row for row in item["measurements"] if row["label"] not in displayed
        ]
    return [title for title, _ in columns]
