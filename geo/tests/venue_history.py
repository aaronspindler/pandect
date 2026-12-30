"""Offline qualification on generated, bounded Overpass examples only."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise

from geo.coordinates import coordinate, distance_m

MAX_FEATURES = 32
LIMIT = 3


@dataclass(frozen=True)
class Snapshot:
    case: str
    key: str
    metadata: dict
    raw: bytes
    sha256: str
    complete: bool = True

    def read(self):
        if len(self.raw) > 32768 or hashlib.sha256(self.raw).hexdigest() != self.sha256:
            raise ValueError("Snapshot unavailable or changed.")
        payload = json.loads(self.raw)
        rows = payload["elements"]
        if not isinstance(rows, list) or len(rows) > MAX_FEATURES:
            raise ValueError("Outside the study limit.")
        features = [feature(item) for item in rows]
        if len({f["ref"] for f in features}) != len(features):
            raise ValueError("Duplicate feature reference.")
        return features, payload


def feature(item):
    """Only generated shop points and simple four-corner footprints."""
    kind, number, tags = item["type"], item["id"], item["tags"]
    if type(number) is not int or number <= 0:
        raise ValueError("Invalid feature ID.")
    if kind == "node":
        points = [coordinate(item["lat"], item["lon"])]
    elif kind == "way" and len(item["geometry"]) == 5:
        ring = [coordinate(p["lat"], p["lon"]) for p in item["geometry"]]
        points = ring[:-1]
        # Each side of the generated rectangles changes exactly one axis.
        if (
            ring[0] != ring[-1]
            or len(set(points)) != 4
            or any(len(set(axis)) != 2 for axis in zip(*points, strict=True))
            or any(
                lat1 != lat2 and lon1 != lon2
                for (lat1, lon1), (lat2, lon2) in pairwise(ring)
            )
        ):
            raise ValueError("Unsupported footprint.")
    else:
        raise ValueError("Unsupported geometry.")
    center = tuple(sum(axis) / len(axis) for axis in zip(*points, strict=True))
    outline = "Point"
    if kind == "way":
        sw, ne = min(points), max(points)
        width = distance_m(sw, (sw[0], ne[1]))
        height = distance_m(sw, (ne[0], sw[1]))
        outline = f"Footprint {width:.1f} × {height:.1f} m"
    return {
        "ref": f"{kind}/{number}",
        "outline": outline,
        "name": tags["name"],
        "category": tags["shop"],
        "address": f"{tags['addr:housenumber']} {tags['addr:street']}",
        "unit": tags.get("addr:unit"),
        "geometry": "Point" if kind == "node" else "Footprint",
        "vertices": sorted(points),
        "center": center,
    }


def date_clause(when):
    return when.astimezone(UTC).strftime('[date:"%Y-%m-%dT%H:%M:%SZ"]')


def coverage(snapshot, payload):
    meta = snapshot.metadata
    if not snapshot.complete or payload.get("remark"):
        return "Partial response or processing coverage."
    if not all(
        meta.get(key)
        for key in (
            "source_name",
            "endpoint",
            "reference_version",
            "attribution",
            "retrieved_at",
            "source_ids",
            "query",
            "reference_key",
        )
    ):
        return "Missing source, attribution or observation information."
    raw_date = payload.get("osm3s", {}).get("timestamp_osm_base")
    try:
        requested, dataset, reported, retrieved = [
            datetime.fromisoformat(value)
            for value in (
                meta.get("requested_as_of"),
                meta.get("dataset_timestamp"),
                raw_date,
                meta["retrieved_at"],
            )
        ]
        if not all(d.tzinfo for d in (requested, dataset, reported, retrieved)):
            raise ValueError
    except TypeError, ValueError:
        return "Missing or ambiguous history dates."
    if dataset != reported or not requested <= dataset <= retrieved:
        return "Unverified dataset date or insufficient history."
    if requested.microsecond or meta["query"].count(date_clause(requested)) != 1:
        return "The query does not support the requested date."
    return ""


def candidate(left, right):
    same = left["ref"] == right["ref"]
    distance = distance_m(left["center"], right["center"])
    if not same and distance > 25:
        return None
    reasons = ["Same typed ID" if same else "Different typed ID"]
    score = 0
    for key, weight in (("name", 2), ("category", 1), ("address", 1), ("unit", 3)):
        label = key.title()
        if not left[key] or not right[key]:
            reasons.append(f"{label} unknown")
        elif left[key].casefold() == right[key].casefold():
            score += weight
            reasons.append(f"{label} agrees")
        else:
            score -= weight
            change = "changed" if same else "differs"
            if key in {"address", "unit"}:
                change = "conflicts"
            reasons.append(f"{label} {change}")
    if left["geometry"] != right["geometry"]:
        reasons.append("Different geometry types")
    elif left["vertices"] != right["vertices"]:
        if same:
            reasons.append(
                "Point shifted" if left["geometry"] == "Point" else "Outline changed"
            )
        else:
            reasons.append("Different geometry")
    else:
        reasons.append("Same geometry")
    return {
        "ref": right["ref"],
        "same_id": same,
        "distance_m": round(distance, 2),
        "reasons": reasons,
        "order": (not same, -score, round(distance)),
    }


def shortlist(left, later):
    choices = [c for right in later if (c := candidate(left, right))]
    choices.sort(key=lambda c: (c["order"], c["ref"]))
    tied = (
        len(choices) > LIMIT and choices[LIMIT]["order"] == choices[LIMIT - 1]["order"]
    )
    kept = choices[:LIMIT]
    previous = None
    rank = 0
    for index, row in enumerate(kept, start=1):
        order = row.pop("order")
        if order != previous:
            rank = index
            previous = order
        row["rank"] = rank
    return {
        "ranked": kept,
        "id": [row["ref"] for row in kept if row["same_id"]],
        "omitted": len(choices) - len(kept),
        "cut_tie": tied,
    }


def compare(first, second):
    if first.case != second.case:
        raise ValueError("Choose both snapshots in the current case.")
    before, raw_a = first.read()
    after, raw_b = second.read()
    a, b = first.metadata, second.metadata
    issue = coverage(first, raw_a) or coverage(second, raw_b)
    if not issue:
        start, end = (datetime.fromisoformat(m["requested_as_of"]) for m in (a, b))
        if start >= end:
            issue = "Choose increasing historical dates."
        elif any(
            a[k] != b[k] for k in ("source_name", "endpoint", "reference_version")
        ):
            issue = "Different map sources or dataset versions."
        elif a["query"].replace(date_clause(start), date_clause(end)) != b["query"]:
            issue = "The areas or filters differ."
    return {
        "before": before,
        "after": after,
        "issue": issue,
        "comparisons": {} if issue else {v["ref"]: shortlist(v, after) for v in before},
    }
