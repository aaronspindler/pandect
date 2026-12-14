"""Generated exhibits and controlled comparisons. No case data or stored files."""

import io
import random
from collections import Counter

from PIL import Image, ImageDraw, ImageFont


def encoded(image, fmt="JPEG", quality=80):
    stream = io.BytesIO()
    image.save(stream, fmt, quality=quality)
    return stream.getvalue()


def scene(kind="circles", seed=1003):
    rng = random.Random(seed)
    image = Image.new("RGB", (720, 480), "white")
    draw = ImageDraw.Draw(image)
    for y in (0, 405) if kind == "frame" else (0,):
        draw.rectangle((0, y, 720, y + 75), fill="#442938")
        draw.text(
            (24, y + 10),
            "RIVER + WOOD    /   2026   WINTER   SERIES   01",
            font=ImageFont.load_default(size=26),
        )
        draw.text(
            (40, y + 45),
            "HISTORIC  NORTH   /   EXHIBITION   /   CALL  FOR  ENTRIES   /   "
            "SERIES  2026",
            font=ImageFont.load_default(size=17),
        )
    if kind == "textures":
        import numpy as np

        noise = np.random.default_rng(seed).integers(
            0, 256, (190, 360, 3), dtype=np.uint8
        )
        image.paste(Image.fromarray(noise).resize((720, 400)), (0, 80))
        return image
    for i in range(8 if kind == "text" else 100):
        color = tuple(rng.randrange(220) for _ in range(3))
        x = rng.randrange(680)
        y = rng.randrange(78, 355 if kind == "frame" else 430)
        if kind == "text":
            number = rng.randrange(1_000_000_000)
            draw.text(
                (40, 99 + i * 44),
                f"NORTH  {number:09d}       3F    # {number:09d}   ",
                font=ImageFont.load_default(size=27),
                fill=color,
            )
        elif kind == "circles":
            draw.ellipse(
                (x, y, x + rng.randrange(15, 52), y + rng.randrange(14, 50)),
                fill=color,
                outline=0,
            )
        elif kind == "lines":
            draw.line(
                (x, y, rng.randrange(720), rng.randrange(78, 470)), fill=color, width=2
            )
        else:
            draw.rectangle(
                (x, y, x + rng.randrange(5, 68), y + rng.randrange(8, 50)),
                fill=color,
                outline=0,
            )
    return image


def trials(kind, seed):
    source = scene(kind, seed)
    alternate = "text" if kind != "text" else "circles"
    unrelated = scene("lines" if kind != "lines" else "rectangles", seed + 1200)
    ImageDraw.Draw(unrelated).rectangle((0, 0, 720, 90), fill="white")
    return encoded(source, "PNG"), {
        "resize": encoded(source.resize((420, 280)), quality=55),
        "PNG to JPEG": encoded(source, quality=35),
        "crop": encoded(source.crop((130, 136, 618, 454)), quality=60),
        "small crop": encoded(source.crop((220, 190, 500, 380)), quality=55),
        "lookalike": encoded(scene(kind, seed + 100)),
        "changed design": encoded(scene(alternate, seed)),
        "unrelated": encoded(unrelated),
    }


def jpeg_recompression(kind, seed):
    original = encoded(scene(kind, seed), quality=85)
    with Image.open(io.BytesIO(original)) as jpeg:
        return original, {"JPEG recompression": encoded(jpeg, quality=35)}


def crop_trials(kind, seed):
    source = scene(kind, seed)
    other = scene(kind, seed + 100)
    rng = random.Random(seed)
    width, height = rng.randint(240, 320), rng.randint(160, 220)
    x, y = rng.randint(0, 720 - width), rng.randint(0, 480 - height)
    box = (x, y, x + width, y + height)
    crop = source.crop(box)
    corner = other.crop((0, 0, 280, 190))
    # Only the right-hand 180 pixels align. A convincing fit over that strip
    # cannot account for the rest of this composite.
    composite = corner.copy()
    composite.paste(source.crop((0, 0, 180, 190)), (100, 0))
    return encoded(source, "PNG"), {
        "off-centre crop": encoded(crop, quality=55),
        "enlarged crop": encoded(crop.resize((width * 2, height * 2)), quality=65),
        "rotated crop": encoded(crop.transpose(Image.Transpose.ROTATE_90), quality=65),
        "other design": encoded(other.crop(box), quality=55),
        "shared heading": encoded(corner, quality=55),
        "partial overlap": encoded(composite, quality=60),
    }


def evaluate(generate=trials, *, seeds=range(3000, 3020)):
    """Run the longer synthetic control set manually, outside routine CI."""
    from core.parsers import run_parser
    from image.analysis.similarity import _inconclusive_reason

    candidates = Counter()
    for kind in ("rectangles", "circles", "lines", "text", "textures", "frame"):
        for seed in seeds:
            left, variants = generate(kind, seed)
            for label, right in variants.items():
                parsed = run_parser(
                    "image_similarity", left + right, options={"first_size": len(left)}
                )
                candidates[label] += not _inconclusive_reason(parsed)
    return dict(candidates)
