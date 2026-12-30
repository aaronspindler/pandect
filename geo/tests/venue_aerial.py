"""Generated north-up PNG pair with WGS84 world files and per-tile dates."""

import hashlib
import io

from PIL import Image, ImageDraw

from geo.tests.venue_examples import ORIGIN, position

# Each focus is the centre of the same 24 by 16 metre window in both panels.
FOCUSES = (
    (
        "Gate",
        0,
        0,
        "The striped arm appears across the lane and then beside it. "
        "A possible change. The photographs cannot date it.",
    ),
    (
        "Roof",
        -24,
        12,
        "The roof and lane both shift east by about 1 m. "
        "This fits the alignment uncertainty. The roof is unchanged.",
    ),
    (
        "Tree",
        24,
        0,
        "The shadows point in different directions. The tree is unchanged.",
    ),
    ("West edge", -43, 0, "Only A covers this position. Leave the comparison open."),
    (
        "North corner",
        38,
        20,
        "B lacks this tile. A blank area cannot establish removal.",
    ),
    (
        "South corner",
        38,
        -20,
        "B has pixels but no local capture date. Withhold a dated comparison.",
    ),
)


def inside(box, x, y):
    west, south, east, north = box
    return west <= x < east and south <= y < north


def inspect(image, x, y):
    if not inside(image["extent"], x, y):
        return "Outside footprint"
    for box, window in image["tiles"]:
        if inside(box, x, y):
            return window or "Unknown acquisition"
    return "Missing tile"


def surveys():
    return (
        survey(
            "A",
            -48,
            0.2,
            "2024-03-12",
            [((-48, -32, 48, 32), "2024-01-06 to 2024-01-07")],
        ),
        survey(
            "B",
            -40,
            0.1,
            "2025-04-20",
            [
                ((-40, -32, 16, 32), "2025-01-18 to 2025-01-19"),
                ((16, -32, 36, 32), "2025-02-01"),
                ((36, 0, 56, 16), "2025-02-01"),
                ((36, -32, 56, 0), None),
            ],
        ),
    )


def survey(label, west, scale, published, tiles):
    """Draw only known fixtures. No supplied URLs, imagery or decoders."""
    raster = Image.new("RGBA", (round(96 / scale), round(64 / scale)), "#90a680")
    draw = ImageDraw.Draw(raster)
    later = label == "B"
    shift = 1 if later else 0

    def xy(x, y):
        return round((x + shift - west) / scale), round((32 - y) / scale)

    def box(x, y, w, h, color):
        draw.rectangle((xy(x, y), xy(x + w, y - h)), fill=color)

    def stripe(x, y, end, top, color, width):
        draw.line((xy(x, y), xy(end, top)), fill=color, width=round(width / scale))

    box(-7, 32, 14, 64, "#d7cbb4")
    box(-5, 32, 10, 64, "#65676b")
    for y in range(-32, 33, 6):
        stripe(0, y, 0, y + 2, "#f4e1b8", 0.3)
    box(-42, 28, 35, 54, "#b4b8b4")
    box(-7, -12, 4, 10, "#65676b")
    box(-36, -12, 32, 10, "#797c80")
    for x in range(-35, -9, 3):
        stripe(x, -12, x, -17, "#faf4dd", 0.2)
    shadow = 3 if later else -3
    box(-34 + shadow, 21 - 3, 21, 17, "#48534f")
    box(-34, 21, 21, 17, "#546d80")
    for y in range(6, 21, 2):
        stripe(-34, y, -13, y, "#71899b", 0.2)
    box(-32, 16, 5, 3, "#c1d5db")
    box(-20, 16, 5, 3, "#c1d5db")
    box(-34, 5, 21, 1, "#ecd9b8")
    for x, y in ((24, 0), (12, 12), (30, -14), (22, 18), (10, -20), (39, -14)):
        for dx, dy, r, color in (
            (shadow, -2, 4, "#4c6053"),
            (0, 0, 4, "#456c50"),
            (-1, 1, 2.6, "#668754"),
        ):
            draw.ellipse(
                (xy(x + dx - r, y + dy + r), xy(x + dx + r, y + dy - r)), fill=color
            )
    for start, end in ((-48, -6), (6, 19)):
        stripe(start, 0, end, 0, "#d6cbbb", 0.6)
        for x in range(start, end + 1, 3):
            box(x, 0.5, 0.6, 1, "#50463d")
    for x in (-6, 5):
        box(x, 0.8, 1.2, 1.6, "#282c32")
    for i in range(11):
        color = "#ffefe0" if i % 2 else "#da342c"
        if later:
            stripe(-5, i, -5, i + 1, color, 0.8)
        else:
            stripe(-5 + i, 0, -4 + i, 0, color, 0.8)
    if later:
        # Transparent outside B's available tiles, independent of registration.
        draw.rectangle(
            (round((36 - west) / scale), 0, raster.width, round(16 / scale) - 1),
            fill=(0, 0, 0, 0),
        )
    buffer = io.BytesIO()
    raster.save(buffer, "PNG")
    png = buffer.getvalue()
    lat, lon = position(west + scale / 2, 32 - scale / 2)
    dx = position(scale, 0)[1] - position(0, 0)[1]
    dy = position(0, -scale)[0] - position(0, 0)[0]
    return {
        "label": label,
        "credit": f"Quay training survey {label} · Generated fixture",
        "extent": (west, -32, west + 96, 32),
        "resolution_m": scale,
        "alignment_m": 1,
        "published": published,
        "tiles": tiles,
        "world_crs": "EPSG:4326, longitude then latitude",
        "coverage_grid": {
            "origin": "Observation L-17",
            "origin_lon_lat": (ORIGIN[1], ORIGIN[0]),
            "axes": "east, north in metres",
            "bounds": "west, south, east, north",
            "edges": "West and south included, east and north excluded.",
        },
        "world": f"{dx}\n0\n0\n{dy}\n{lon}\n{lat}\n",
        "png": png,
        "sha256": hashlib.sha256(png).hexdigest(),
    }
