"""Render the two fixed exercises. No case, image, map or external lookup."""

import argparse
import json
from datetime import date
from pathlib import Path

from django.template import Context, Engine

from geo.coordinates import distance_m
from geo.tests.daylight import clock, direction
from geo.tests.hourly_weather import example


def exercise(*, as_json=False):
    inputs = {
        "day": date(2026, 3, 12),
        "point": (43.65, -79.38),
        "zone": "America/Toronto",
        "minutes": 15,
        "date_source": "Permit D, line 2",
        "position_source": "Site plan A, post 4",
    }
    times = clock(literal="5:56", **inputs)
    early, late = times["readings"]
    weather = example()
    context = {
        "scope": "Fictional captions and locations. Offline public station replay.",
        "clock": times,
        "angles": "Degrees, geometric elevation, bearings clockwise from true north.",
        "unoriented": direction(late, 72, ""),
        "early": direction(early, 72, "Survey B"),
        "late": direction(late, 72, "Survey B"),
        "shadow_limit": (
            "Only compare a vertical post on level ground in direct sunlight. "
            "Indoors, cloud, terrain, reflections or artificial lighting can "
            "make the direction inconclusive."
        ),
        "horizon": clock(literal="7:35", **inputs)["readings"][0],
        "weather": weather,
        "offset_m": distance_m(
            weather["chosen"]["point"], weather["hours"][1]["point"]
        ),
        "claim": "A caption describes snow at the outdoor stage.",
        "limits": (
            "Neither exercise authenticates a photograph, places a person, "
            "or establishes conditions at the camera. No time has been selected."
        ),
    }
    if as_json:
        return json.dumps(context, indent=2, ensure_ascii=False, allow_nan=False)
    context["controls"] = [weather[key] for key in ("shifted", "summer", "gap")]
    template = Path(__file__).with_suffix(".html").read_text()
    return (
        Engine()
        .from_string(template)
        .render(Context(context, use_tz=False, use_l10n=False))
    )


if __name__ == "__main__":
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    options = parser.parse_args()
    django.setup()
    print(exercise(as_json=options.json))
