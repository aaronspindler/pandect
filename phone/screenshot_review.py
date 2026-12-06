"""Bounded interpretation and readiness checks for screenshot review."""

import re
from collections import Counter, defaultdict
from datetime import date, datetime
from itertools import dropwhile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError
from django.utils import timezone

from core.csv_import import utc_candidates
from core.evidence.queries import scoped_evidence
from core.evidence.types import KINDS
from people.models import Person
from phone.analysis.screenshot_messages import MAX_MESSAGE_BYTES
from phone.screenshot_matches import match_candidate, project_match

SIDES = ("left", "right")
TIME_KINDS = ("", "screenshot", "evidence", "estimated_date", "estimated_at")
ROW_FIELDS = {
    "text",
    "side",
    "text_confirmed",
    "excluded",
    "time_kind",
    "time_value",
    "time_zone",
    "time_source_kind",
    "time_source_id",
}
CLOCK_FIELDS = {
    "time_kind",
    "time_value",
    "time_zone",
    "time_source_kind",
    "time_source_id",
}


def chosen_person(case, value):
    if not value:
        return ""
    if isinstance(value, dict):
        person = Person(
            case=case,
            first_name=value.get("first_name", value.get("name", "")).strip(),
            last_name=value.get("last_name", "").strip(),
            phone_number=value.get("phone", "").strip(),
            email=value.get("email", "").strip(),
        )
        person.full_clean()
        person.save()
        return str(person.pk)
    try:
        return str(case.people.get(pk=value).pk)
    except ValidationError, Person.DoesNotExist:
        raise ValidationError("Choose a person in this case.") from None


def clock_value(kind, value, zone):
    try:
        if kind == "estimated_date":
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError
            return date.fromisoformat(value)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?", value):
            raise ValueError
        moments = utc_candidates(datetime.fromisoformat(value), ZoneInfo(zone))
    except ValueError, ZoneInfoNotFoundError, OverflowError:
        raise ValidationError("Enter a valid sent date, time, and timezone.") from None
    if len(moments) != 1:
        raise ValidationError("Choose a local time with one unambiguous UTC instant.")
    return moments.pop()


def _clock_source(case, kind, identifier):
    if not isinstance(kind, str) or kind not in KINDS or not identifier:
        raise ValidationError("Choose supporting evidence in this case.")
    try:
        return scoped_evidence(case, kind).filter(is_archived=False).get(pk=identifier)
    except ValidationError, KINDS[kind].DoesNotExist:
        raise ValidationError(
            "Choose active supporting evidence in this case."
        ) from None


def edit_row(case, actor, row, previous, edits):
    if not isinstance(edits, dict) or edits.keys() - ROW_FIELDS:
        raise ValidationError("Choose valid message review fields.")
    value = previous | edits
    text = value.get("text", row["raw_text"])
    if (
        not isinstance(text, str)
        or "\x00" in text
        or len(text.encode()) > MAX_MESSAGE_BYTES
    ):
        raise ValidationError("The reviewed message exceeds the text limit.")
    if value.get("side", row["side"]) not in (*SIDES, "unknown") or any(
        key in value and type(value[key]) is not bool
        for key in ("text_confirmed", "excluded")
    ):
        raise ValidationError("Choose a valid message sender and review decision.")
    if not CLOCK_FIELDS.intersection(edits):
        return value
    if previous.get("clock") and all(
        value.get(key, "") == previous.get(key, "") for key in CLOCK_FIELDS
    ):
        return value
    kind = value.get("time_kind", "")
    if kind not in TIME_KINDS:
        raise ValidationError("Choose a valid basis for the sent time.")
    if not kind:
        return {
            key: val
            for key, val in value.items()
            if key
            not in CLOCK_FIELDS
            | {"time_source_sha256", "time_set_by", "time_set_at", "clock"}
        }
    raw = value.get("time_value", "")
    zone = value.get("time_zone", "")
    if not isinstance(raw, str) or not isinstance(zone, str) or len(zone) > 64:
        raise ValidationError("Enter a valid sent date, time, and timezone.")
    moment = clock_value(kind, raw, zone)
    source_kind, source_id, checksum = "", "", ""
    if kind in ("screenshot", "evidence"):
        source_kind = "image" if kind == "screenshot" else value.get("time_source_kind")
        source_id = value.get("time_source_id") or (
            row["image"].pk if kind == "screenshot" else None
        )
        source = _clock_source(case, source_kind, source_id)
        source_id, checksum = str(source.pk), source.sha256
    return value | {
        "time_source_kind": source_kind,
        "time_source_id": source_id,
        "time_source_sha256": checksum,
        "time_zone": "" if kind == "estimated_date" else zone,
        "clock": moment.isoformat(),
        "time_set_by": str(actor.pk),
        "time_set_at": timezone.now().isoformat(),
    }


def candidate_rows(images, state):
    saved = state.get("rows", {})
    published = state.get("published", {})
    rows = []
    for entry in images:
        image, candidates = entry["image"], entry["messages"]
        for candidate in candidates:
            key = f"{image.pk}:{candidate['ordinal']}"
            row = (
                {
                    "id": key,
                    "image": image,
                    "position": len(rows),
                    "raw_text": candidate["text"],
                    "raw_side": candidate["side"],
                    "time_kind": "",
                    "time_value": "",
                    "time_zone": "",
                    "time_source_kind": "",
                    "time_source_id": "",
                    "excluded": False,
                    "text_confirmed": False,
                    "state": "held",
                    "reasons": [],
                    "message_id": "",
                }
                | candidate
                | saved.get(key, {})
            )
            if key in published:
                row["state"], row["message_id"] = published[key]
            rows.append(row)
    return rows


def _published_text(case, rows):
    ids = {row["message_id"] for row in rows if row["message_id"]}
    if not ids:
        return
    messages = {
        str(pk): body
        for pk, body in scoped_evidence(case, "text-message")
        .filter(pk__in=ids, screenshot_context__case=case)
        .values_list("pk", "body")
    }
    for row in rows:
        identifier = row["message_id"]
        if identifier in messages:
            row["text"] = messages[identifier]
        elif identifier:
            row["message_id"] = ""


def _overlap_key(row):
    if (row["partial"] and not row["text_confirmed"]) or row["side"] not in SIDES:
        return row["id"], ""
    return row["side"], " ".join(row["text"].casefold().split())


def _clipped_edge(row):
    return row["partial"] and not row["text_confirmed"] or not row["text"].strip()


def overlap_pair(by_id, order, key):
    ids = key.split("|")
    if len(ids) != 2:
        return None
    first, second = (by_id.get(key) for key in ids)
    if (
        not first
        or not second
        or any(row["message_id"] or row["excluded"] for row in (first, second))
    ):
        return None
    adjacent = zip(order, order[1:], strict=False)
    if (str(first["image"].pk), str(second["image"].pk)) in adjacent:
        return {"id": key, "first": first, "second": second, "decision": ""}
    return None


def suggestions_for(rows, order, decisions, published):
    by_image = defaultdict(list)
    for row in rows:
        by_image[str(row["image"].pk)].append(row)
    suggestions = []
    ordered = [by_image[key] for key in order]
    for earlier, later in zip(ordered, ordered[1:], strict=False):
        # Fragments often frame a shared region. Compare the complete anchors
        # beside them and leave the fragments in the review.
        earlier = list(dropwhile(_clipped_edge, reversed(earlier)))[::-1]
        later = list(dropwhile(_clipped_edge, later))
        tail, head = list(map(_overlap_key, earlier)), list(map(_overlap_key, later))
        for count in range(min(len(tail), len(head)), 0, -1):
            if tail[-count:] != head[:count] or any(
                not text for _, text in head[:count]
            ):
                continue
            if count == 1 and (
                len(head[0][1]) < 16
                or tail.count(head[0]) != 1
                or head.count(head[0]) != 1
            ):
                continue
            for first, second in zip(earlier[-count:], later[:count], strict=True):
                key = f"{first['id']}|{second['id']}"
                prior_first, prior_second = (
                    published.get(first["id"]),
                    published.get(second["id"]),
                )
                if prior_first or prior_second:
                    decision = (
                        "match"
                        if prior_first
                        and prior_second
                        and prior_first[1] == prior_second[1]
                        else "separate"
                    )
                elif first["excluded"] or second["excluded"]:
                    decision = "separate"
                else:
                    decision = decisions.get(key, "")
                suggestions.append(
                    {"id": key, "first": first, "second": second, "decision": decision}
                )
            break
    suggested_keys = {row["id"] for row in suggestions}
    by_id = {row["id"]: row for row in rows}
    for key in decisions.keys() - suggested_keys:
        if pair := overlap_pair(by_id, order, key):
            suggestions.append(pair | {"decision": decisions[key]})
    return suggestions


def _active_time_sources(case, rows):
    by_kind = defaultdict(set)
    for row in rows:
        if row["time_source_kind"]:
            by_kind[row["time_source_kind"]].add(row["time_source_id"])
    return {
        (kind, str(pk)): digest
        for kind, ids in by_kind.items()
        for pk, digest in scoped_evidence(case, kind)
        .filter(pk__in=ids, is_archived=False)
        .values_list("pk", "sha256")
    }


def matched_groups(rows, pairs):
    groups = {row["id"]: [row] for row in rows}
    for pair in pairs:
        first, second = pair["first"]["id"], pair["second"]["id"]
        if groups[first] is not groups[second]:
            merged = groups[first] + groups[second]
            if len({row["image"].pk for row in merged}) != len(merged):
                raise ValidationError(
                    "One message can use only one region from each screenshot."
                )
            for row in merged:
                groups[row["id"]] = merged
    return [group for key, group in groups.items() if group[0]["id"] == key]


def _group_clock(group, active_sources, reasons):
    clocks = [row for row in group if row.get("clock")]
    recorded = [row for row in clocks if row["time_source_id"]]
    available = [
        row
        for row in recorded
        if active_sources.get((row["time_source_kind"], row["time_source_id"]))
        == row["time_source_sha256"]
    ]
    if recorded and len(available) != len(recorded):
        reasons.append("A sent-time source is archived or unavailable.")
    if len(clocks) > 1:
        reasons.append(
            "Choose the sent-time source to retain. "
            "Clear the time on the other matching rows."
        )
    elif not clocks:
        reasons.append("Confirm a sent time or enter an estimate.")
    return clocks[0] if clocks else None


def project(case, run, images, state, revision):
    people = {"left": "", "right": ""} | state.get("people", {})
    present = {
        str(pk)
        for pk in case.people.filter(
            pk__in=[key for key in people.values() if key]
        ).values_list("pk", flat=True)
    }
    mapped = all(people[side] in present for side in SIDES)
    confirmed_order = bool(state.get("order"))
    rows = candidate_rows(images, state)
    published = state.get("published", {})
    suggestions = suggestions_for(
        rows,
        [str(entry["image"].pk) for entry in images],
        state.get("matches", {}),
        published,
    )
    _published_text(case, rows)
    unresolved = {
        row["id"]
        for suggestion in suggestions
        if not suggestion["decision"]
        for row in (suggestion["first"], suggestion["second"])
    }
    ready = []
    decisions = state.get("group_matches", {})
    targets = {}
    active_sources = _active_time_sources(case, rows)
    matches = (pair for pair in suggestions if pair["decision"] == "match")
    for group in matched_groups(rows, matches):
        group.sort(key=lambda row: row["position"])
        if any(row["id"] in published for row in group):
            continue
        primary, *duplicates = group
        if primary["excluded"]:
            primary["state"] = "excluded"
            continue
        reasons = []
        if not mapped:
            reasons.append("Choose both people in this chat.")
        if not confirmed_order:
            reasons.append("Confirm the screenshot order.")
        if any(row["image"].is_archived for row in group):
            reasons.append("A source screenshot is archived.")
        if any(row["id"] in unresolved for row in group):
            reasons.append("Decide whether the screenshots show the same message.")
        if primary["side"] not in SIDES or any(
            row["side"] != primary["side"] for row in duplicates
        ):
            reasons.append("Confirm who wrote the message.")
        if any(
            not row["text"].strip() or (row["partial"] and not row["text_confirmed"])
            for row in group
        ):
            reasons.append("Review the visible text or exclude this message.")
        if any(row["text"].strip() != primary["text"].strip() for row in duplicates):
            reasons.append("Resolve the different text in these matching screenshots.")
        clock = _group_clock(group, active_sources, reasons)
        if not reasons:
            candidate = match_candidate(group, people, images)
            candidate["time_value"] = clock["time_value"]
            candidate["time_zone"] = clock["time_zone"]
            candidate["estimated"] = clock["time_kind"] in (
                "estimated_date",
                "estimated_at",
            )
            decision, match_error = project_match(case, candidate, decisions, targets)
            for row in group:
                row["group_candidate"] = candidate
                row["group_match"] = decision
                row["group_match_pending"] = bool(match_error)
            if match_error:
                reasons.append(match_error)
        if reasons:
            for row in group:
                row["reasons"] = reasons
            continue
        primary["state"] = "ready"
        primary["approval"] = "|".join(row["id"] for row in group)
        if decision is not None:
            primary["approval"] += f"/{decision['version']}"
        for row in duplicates:
            row["state"] = "matched"
        ready.append((primary, duplicates, clock))
    counts = dict.fromkeys(("ready", "held", "excluded", "published", "matched"), 0)
    counts.update(Counter(row["state"] for row in rows))
    return {
        "run": run,
        "revision": revision,
        "images": [
            {
                key: entry[key]
                for key in (
                    "image",
                    "status",
                    "reason",
                    "published_review",
                    "published_elsewhere",
                )
            }
            | {"published_message_id": entry.get("published_message_id")}
            for entry in images
        ],
        "confirmed_order": confirmed_order,
        "people": people,
        "rows": rows,
        "suggestions": suggestions,
        "counts": counts,
        "_ready": ready,
    }
