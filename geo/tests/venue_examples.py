"""Fictional archived shop labels in one 500 m window, without a basemap."""

import hashlib
import json
import math
from datetime import datetime

from django.test import override_settings

from geo.analysis.external.geographic_context import ContextClient
from geo.coordinates import EARTH_RADIUS_M
from geo.tests.test_geographic_context import MAP_SETTINGS
from geo.tests.venue_history import Snapshot

ORIGIN = (43.65, -79.38)


def position(east, north):
    lat, lon = ORIGIN
    return (
        lat + math.degrees(north / EARTH_RADIUS_M),
        lon + math.degrees(east / EARTH_RADIUS_M) / math.cos(math.radians(lat)),
    )


def shop(number, east, name, category, address, unit=None, width=None):
    tags = {
        "name": name,
        "shop": category,
        "addr:street": "Example Quay",
        "addr:housenumber": str(address),
    }
    if unit:
        tags["addr:unit"] = unit

    def point(x, y):
        lat, lon = position(x, y)
        return {"lat": lat, "lon": lon}

    if not width:
        return {"type": "node", "id": number, **point(east, 0), "tags": tags}
    a, b = east - width / 2, east + width / 2
    corners = [point(a, -4), point(b, -4), point(b, 4), point(a, 4)]
    nodes = list(range(number * 10, number * 10 + 4))
    return {
        "type": "way",
        "id": number,
        "tags": tags,
        "nodes": nodes + nodes[:1],
        "geometry": corners + corners[:1],
    }


@override_settings(**MAP_SETTINGS)
def pair():
    client = ContextClient()

    def snapshot(key, year, features):
        when = datetime.fromisoformat(f"{year}-02-01T12:00:00Z")
        dataset = f"{year}-02-02T00:00:00Z"
        raw = json.dumps(
            {
                "version": 0.6,
                "osm3s": {"timestamp_osm_base": dataset},
                "elements": features,
            },
            indent=2,
        ).encode()
        metadata = {
            "source_name": client.name,
            "reference_version": client.version,
            "endpoint": client.endpoint,
            "attribution": client.attribution,
            "reference_key": "context-1",
            "query": client.query(ORIGIN, 500, when),
            "requested_as_of": when.isoformat(),
            "dataset_timestamp": dataset,
            "retrieved_at": f"{year}-02-03T10:00:00Z",
            "source_ids": ["Observation L-17"],
        }
        return Snapshot("Quay", key, metadata, raw, hashlib.sha256(raw).hexdigest())

    first = snapshot(
        "Map A",
        2024,
        [
            shop(11, 0, "Lantern Books", "books", 2, "A"),
            shop(21, 80, "Main Bake", "bakery", 8, "A"),
            shop(31, 160, "Kite", "toys", 12),
            shop(41, 240, "Poppy", "florist", 14, "4"),
            shop(51, 320, "Pencil", "stationery", 20, "A"),
            shop(61, 400, "Fig", "greengrocer", 26, width=12),
            shop(71, -80, "Blue Cycle", "bicycle", 7),
            shop(81, -160, "Box", "clothes", 13, width=20),
            shop(91, -240, "Old Rope", "outdoor", 19),
            shop(101, -320, "Dune", "shoes", 25),
            shop(111, -400, "Wool", "fabric", 31, "1"),
        ],
    )
    second = snapshot(
        "Map B",
        2025,
        [
            shop(11, 0, "Lightship Books", "books", 2, "A"),
            shop(122, 81, "Main Bake", "bakery", 8, "B"),
            shop(121, 84, "Main Bake", "bakery", 8, "A"),
            shop(131, 158, "Kite", "toys", 12, "1"),
            shop(132, 162, "Kite", "toys", 12, "2"),
            shop(41, 240, "Earth Tea", "tea", 14, "4"),
            shop(51, 320, "Elm", "shoes", 20, "B", width=6),
            shop(151, 327, "Pencil", "stationery", 20, "A", width=6),
            shop(61, 400, "Fig", "greengrocer", 26, width=16),
            shop(71, -48, "Blue Cycle", "bicycle", 7),
            shop(181, -165, "Box", "clothes", 13, "A", width=10),
            shop(182, -155, "Box", "clothes", 13, "B", width=10),
            shop(191, -199, "Old Rope", "outdoor", 19),
            shop(211, -398, "Wool", "fabric", 31, "2"),
        ],
    )
    return first, second
