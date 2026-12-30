"""Offline Example Quay qualification. Input is limited to generated rows here."""

import argparse
import csv
import json
import re
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from django.template import Context, Engine
from django.test import override_settings

from geo.address_register import (
    address_register_revision,
    build_address_register,
    parse_civic_address,
)

ADDRESS = "18 Oak Street, Example Quay, ON"
REPORTS = (
    f"Unit 1, {ADDRESS}",
    f"2-{ADDRESS}",
    ADDRESS,
    f"Unit 9, {ADDRESS}",
    "Oak Street at Elm",
    "Oak Street between Elm and Pine",
    "Union Street between Elm and Pine",
    "Oak Street between Elm and Fir",
    "Oak Street at Bridge",
    "Oak Street",
    "Oak Street between Elm and Elm",
    "Oak Street at Park",
)
# Metres east and south of a synthetic origin. Overpass H and bend C
# have identical coordinates without a shared junction ID.
NODES = {
    "A": (12, 90),
    "B": (60, 90),
    "C": (140, 64),
    "D": (225, 90),
    "E": (268, 90),
    "F": (60, 15),
    "G": (60, 145),
    "H": (140, 64),
    "I": (140, 15),
    "J": (140, 145),
    "K": (225, 15),
    "L": (225, 145),
}
# Each way is one ordered, unbranched path. Cross street names are literal.
WAYS = {
    "o1": ("Oak Street", "ABCDE"),
    "e1": ("Elm", "FBG"),
    "p1": ("Pine", "KDL"),
    "u1": ("Union Street", "FK"),
    "u2": ("Union Street", "GL"),
    "b1": ("Bridge", "IHJ"),
    "r1": ("Park", "AF"),
    "r2": ("Park", "EL"),
}
RELEASE = "2026-06-26"


def write_rows(path, rows):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


@contextmanager
def sample_register():
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        source, location, index = (
            root / "addresses.csv",
            root / "locations.csv",
            root / "index",
        )
        building = str(UUID(int=18))
        write_rows(
            source,
            [
                {
                    "LOC_GUID": building,
                    "ADDR_GUID": str(UUID(int=unit)),
                    "APT_NO_LABEL": unit,
                    "CIVIC_NO": 18,
                    "CIVIC_NO_SUFFIX": "",
                    "OFFICIAL_STREET_NAME": "Oak",
                    "OFFICIAL_STREET_TYPE": "ST",
                    "OFFICIAL_STREET_DIR": "",
                    "PROV_CODE": "35",
                    "CSD_ENG_NAME": "Example Quay",
                    "CSD_FRE_NAME": "",
                    "MAIL_STREET_NAME": "",
                    "MAIL_STREET_TYPE": "",
                    "MAIL_STREET_DIR": "",
                    "MAIL_MUN_NAME": "",
                    "MAIL_PROV_ABVN": "ON",
                    "MAIL_POSTAL_CODE": f"K1A0A{unit}",
                }
                for unit in (1, 2)
            ],
        )
        write_rows(
            location,
            [{"LOC_GUID": building, "BG_LATITUDE": 43.65, "BG_LONGITUDE": -79.38}],
        )
        build_address_register([source], index, release=RELEASE, locations=[location])
        with override_settings(PANDECT_ADDRESS_REGISTER_PATH=index):
            yield address_register_revision()


# This is a closed vocabulary in one explicitly supplied locality. Do not
# infer a missing road type, shorten names or try a less specific lookup.
CROSSING = re.compile(
    r"([A-Za-z]+ Street) (?:at ([A-Za-z]+)|between ([A-Za-z]+) and ([A-Za-z]+))",
    re.ASCII | re.IGNORECASE,
)


def road_version(ways, nodes):
    return sha256(json.dumps([ways, nodes], sort_keys=True).encode()).hexdigest()


ROAD_VERSION = road_version(WAYS, NODES)


def street_review(literal, ways, nodes):
    result = {
        "shape": "Unresolved",
        "match": "None",
        "precision": "No geometry",
        "recognized": {},
        "unmatched": [],
        "path": [],
    }
    if len(literal) > 200 or not (parts := CROSSING.fullmatch(literal)):
        result["unmatched"] = [literal]
        result["why"] = "Outside the two supported wordings."
        return result
    names = [name for name in parts.groups() if name]
    result["shape"] = "Intersection" if len(names) == 2 else "Between streets"
    if ways is None or nodes is None:
        result["unmatched"] = names
        result["why"] = "The street reference is unavailable."
        return result
    # A missing namesake can create a false match. Even unchanged IDs
    # can hide a moved node, removed bend or new junction.
    if road_version(ways, nodes) != ROAD_VERSION:
        result["unmatched"] = names
        result["why"] = "The street reference is incomplete or changed."
        return result
    for name in names:
        ids = [
            key
            for key, (label, _) in ways.items()
            if label.casefold() == name.casefold()
        ]
        if ids:
            result["recognized"][name] = ids
        else:
            result["unmatched"].append(name)
    if result["recognized"]:
        result["match"] = "Names only"
    if result["unmatched"]:
        result["why"] = "No reference for " + ", ".join(result["unmatched"]) + "."
        return result
    if any(len(ids) != 1 for ids in result["recognized"].values()):
        result["why"] = "Several roads have the same name. Keep every alternative."
        return result
    main, *cross = [ways[result["recognized"][name][0]][1] for name in names]
    if any(
        len(way) < 2 or len(way) != len(set(way)) or not set(way) <= nodes.keys()
        for way in (main, *cross)
    ):
        result["why"] = "The road path is incomplete or repeats a node."
        return result
    ends = []
    for name, road in zip(names[1:], cross, strict=True):
        shared = set(main).intersection(road)
        if len(shared) != 1:
            result["why"] = f"No unique shared junction with {name}."
            return result
        ends.append(main.index(shared.pop()))
    if len(ends) == 2 and ends[0] == ends[1]:
        result["why"] = "Both limits name the same junction."
        return result
    keys = main[min(ends) : max(ends) + 1]
    result.update(
        match=result["shape"],
        precision="Junction estimate" if len(keys) == 1 else "Segment estimate",
        path=[nodes[key] for key in keys],
        node_ids=list(keys),
        why="One shared node."
        if len(keys) == 1
        else "Both junctions and the intervening path are retained.",
    )
    return result


def candidates(literal):
    if literal.startswith("Unit 9,"):
        # A plausible house returned after dropping the unknown unit.
        return [
            {
                "address": ADDRESS,
                "granularity": "house",
                "reference_id": "house-18",
                "latitude": 43.65,
                "longitude": -79.38,
            }
        ]
    if parse_civic_address(literal):
        return []
    return [
        {
            "address": name,
            "granularity": "road",
            "reference_id": key,
            "latitude": 43.65 + i / 1000,
            "longitude": -79.38,
        }
        for i, (key, (name, _)) in enumerate(WAYS.items())
        if literal.startswith(name)
    ]


def civic_review(address, details):
    fields = {"Civic fields": list(address.key[:-1])}
    unmatched = []
    if details["register_reference"]:
        fields["Unit"] = [address.unit]
        match = "Unit"
        why = "One unit record. Both units share a position."
    elif details.get("register_location_reference"):
        match = "Shared building"
        why = "No unit supplied. There is no unique postal record."
    else:
        unmatched = [f"Unit {address.unit}"]
        match = "None"
        why = "The unit is absent. A house without it cannot substitute."
    return {
        "shape": "Civic address",
        "recognized": fields,
        "unmatched": unmatched,
        "match": match,
        "precision": "Building or access estimate"
        if details.get("register_position")
        else "No geometry",
        "why": why,
        "register": details,
    }


def compare():
    from geo.address_assessments import _assess

    rows = []
    with sample_register() as revision:
        for line, literal in enumerate(REPORTS, start=1):
            offered = candidates(literal)
            outcome, reason, point, _, details = _assess(
                literal,
                offered,
                no_match=not offered,
                register_version=revision,
            )
            row = {
                "source": f"reports.txt#L{line}",
                "literal": literal,
                "candidates": offered,
                "outcome": outcome,
                "reason": reason,
                "point": point,
            }
            if address := parse_civic_address(literal):
                row.update(civic_review(address, details))
            else:
                row.update(street_review(literal, WAYS, NODES))
            rows.append(row)
    # Only the first three generated reports have a valid building match.
    reports = "\n".join(REPORTS) + "\n"
    return {
        "method": "Example Quay 1",
        "source": "Generated reports, register rows, geocoder replies and roads.",
        "date": RELEASE,
        "rows": rows,
        "reports": reports,
        "reports_sha256": sha256(reports.encode()).hexdigest(),
        "false_buildings": sum(r["point"] is not None for r in rows[3:]),
        "false_after": sum(
            r["precision"] == "Building or access estimate" for r in rows[3:]
        ),
        "road_sha256": ROAD_VERSION,
        "ways": WAYS,
        "nodes": NODES,
        "baseline_open": sum(r["outcome"] != "clear" for r in rows),
        "remaining": sum(r["outcome"] != "clear" and not r.get("path") for r in rows),
    }


def render(review):
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    roads = [
        [review["nodes"][key] for key in review["ways"][way][1]]
        for way in ("o1", "e1", "p1")
    ]
    return (
        Engine()
        .from_string(template)
        .render(Context({**review, "roads": roads}, use_l10n=False))
    )


if __name__ == "__main__":
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    django.setup()
    review = compare()
    print(json.dumps(review, indent=2) if args.json else render(review))
