"""Build the Quay exercise offline from generated fixtures, without intake."""

import argparse
import base64
import json
from dataclasses import replace
from pathlib import Path

from django.template import Context, Engine

from geo.tests.venue_history import compare


def encoded(content):
    return base64.b64encode(content).decode("ascii")


def render(*, imagery=True, partial=False):
    from geo.tests.venue_aerial import FOCUSES, inspect, surveys
    from geo.tests.venue_examples import ORIGIN, pair, position

    before, after = pair()
    if partial:
        after = replace(after, complete=False)
    review = compare(before, after)
    sources = [
        {
            "label": s.key,
            "case": s.case,
            "sha256": s.sha256,
            "complete": s.complete,
            **s.metadata,
        }
        for s in (before, after)
    ]
    review.update(
        method="Quay typed ID and tag comparison v1",
        sources=sources,
        observation={"title": "Observation L-17", "point": ORIGIN, "radius_m": 500},
    )
    maps = [
        {"metadata": meta, "raw": encoded(s.raw)}
        for meta, s in zip(sources, (before, after), strict=True)
    ]
    rasters = []
    if imagery:
        images = surveys()
        review["focuses"] = [
            {
                "label": label,
                "x": x,
                "y": y,
                "point": position(x, y),
                "note": note,
                "dates": [inspect(image, x, y) for image in images],
            }
            for label, x, y, note in FOCUSES
        ]
        for image in images:
            png = image.pop("png")
            rasters.append(
                {
                    **image,
                    "original": encoded(png),
                    "world_file": encoded(image["world"].encode()),
                    "manifest": encoded(json.dumps(image, indent=2).encode()),
                }
            )
    template = Path(__file__).with_suffix(".html").read_text()
    return (
        Engine()
        .from_string(template)
        .render(
            Context(
                {"review": review, "maps": maps, "rasters": rasters}, use_l10n=False
            )
        )
    )


if __name__ == "__main__":
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--features-only", action="store_true")
    parser.add_argument("--partial", action="store_true")
    args = parser.parse_args()
    django.setup()
    print(render(imagery=not args.features_only, partial=args.partial))
