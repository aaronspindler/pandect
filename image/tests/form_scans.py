"""Offline form comparison experiment. All pixels and references originate here."""

import base64
import hashlib
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from image.tests.similarity_scenes import encoded

SIZE = 760, 860
CORNERS = ((70, 70), (690, 70), (70, 790), (690, 790))
FIELDS = {
    "Total": (134, 288, 626, 390),
    "Date": (134, 410, 626, 512),
    "Approval": (134, 532, 626, 634),
}
LIMIT = 2


def form(*, changed=False, revision="A", offset=(0, 0)):
    page = Image.new("L", SIZE, 255)
    draw = ImageDraw.Draw(page)
    for i, (x, y) in enumerate(CORNERS):
        if i == 3:
            x += offset[0]
            y += offset[1]
        draw.rectangle((x - 9, y - 9, x + 9, y + 9), fill=0)

    def text(x, y, value, size):
        draw.text((x, y), value, font=ImageFont.load_default(size=size), fill=20)

    text(135, 139, "NORTH QUAY    /    PRACTICE FORM", 17)
    text(134, 171, "Payment request", 40)
    text(
        135,
        235,
        f"Reference  2817                              Revision {revision}",
        18,
    )
    for name, (x, y, w, h) in FIELDS.items():
        draw.rectangle((x + 3, y + 3, w - 3, h - 3), outline=80, width=2)
        text(x + 24, y + 37, name, 22)
    for i, c in enumerate("12500"):
        text(365 + i * 40, 317, c, 39)
    dot = 435 if changed else 475
    draw.ellipse((dot, 348, dot + 8, 356), fill=0)
    text(343, 442, "06 DEC 2026", 31)
    draw.rectangle((360, 557, 411, 608), outline=20, width=3)
    if changed:
        draw.line((370, 581, 383, 595, 402, 570), fill=10, width=5)
    text(436, 568, "Approved", 24)
    text(136, 696, "Training material    /    No payment due", 17)
    return np.array(page)


def moved(scan, motion):
    if motion == "margin crop":
        return scan[22:-18, 19:-25].copy()
    if motion == "rotation":
        matrix = cv2.getRotationMatrix2D((380, 430), 2.5, 1)
    elif motion == "skew":
        matrix = np.array([[1, 0.04, -17], [0.02, 1, -7]])
    else:
        raise ValueError(motion)
    return cv2.warpAffine(scan, matrix, SIZE, borderValue=255)


def _marks(scan):
    # Four isolated search windows, entirely outside the inspected fields.
    points = []
    for x, y in CORNERS:
        left, top = x - 53, y - 53
        window = scan[top : y + 53, left : x + 53]
        if not window.size:
            return None
        rows, cols = np.nonzero(window < 110)
        if not 320 <= len(rows) <= 400 or np.ptp(rows) > 22 or np.ptp(cols) > 22:
            return None
        points.append((cols.mean() + left, rows.mean() + top))
    return np.float32(points)


def compare_scans(first, second, *, revision="A"):
    """The caller independently identifies the layout before any registration."""
    if revision != "A":
        return {"reason": "Different form revision"}
    a, b = _marks(first), _marks(second)
    if a is None or b is None:
        return {"reason": "Missing or ambiguous corner mark"}
    matrix = cv2.getAffineTransform(a[:3], b[:3])
    error = float(np.linalg.norm(matrix @ [*a[3], 1] - b[3]))
    trial = {"matrix": matrix, "marks": list(zip(a, b, strict=True)), "error": error}
    if error > LIMIT:
        return trial | {"reason": "Independent corner outside tolerance"}
    regions = {}
    for name, (x, y, right, bottom) in FIELDS.items():
        corners = matrix @ [[x, right, right, x], [y, y, bottom, bottom], [1, 1, 1, 1]]
        low = np.floor(corners.min(axis=1)).astype(int)
        high = np.ceil(corners.max(axis=1)).astype(int)
        if (low < 0).any() or (high > second.shape[::-1]).any():
            return trial | {"reason": "Incomplete field"}
        regions[name] = tuple(map(int, (*low, *high)))
    # Sample B once using one global A-to-B map. Never refit an individual box.
    aligned = cv2.warpAffine(
        second,
        matrix,
        first.shape[::-1],
        flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
        borderValue=255,
    )
    return trial | {"aligned": aligned, "regions": regions}


def changed_fields(first, second):
    """Fixed-window ink reversal proxy for the generated fixtures only."""
    flagged = set()
    for name, (x, y, right, bottom) in FIELDS.items():
        a = first[y:bottom, x:right]
        b = second[y:bottom, x:right]
        if a.shape != b.shape:
            raise ValueError("Field clipped")
        reversals = ((a < 64) & (b > 191)) | ((b < 64) & (a > 191))
        if np.count_nonzero(reversals) >= 32:
            flagged.add(name)
    return flagged


def _png(pixels):
    return encoded(Image.fromarray(pixels), "PNG")


def _url(content):
    return "data:image/png;base64," + base64.b64encode(content).decode("ascii")


def render_trial():
    from django.template import Context, Engine

    from image.previews import marked_preview_region

    first = form()
    second = moved(form(changed=True), "rotation")
    trial = compare_scans(first, second)
    originals = []
    for key, scan in (("a", first), ("b", second)):
        png = _png(scan)
        originals.append(
            {
                "key": key,
                "url": _url(png),
                "sha": hashlib.sha256(png).hexdigest(),
                "size": scan.shape[::-1],
            }
        )
    fields = []
    for name, box in FIELDS.items():
        sides = []
        for original, pixels, region in zip(
            originals,
            (first, trial["aligned"]),
            (box, trial["regions"][name]),
            strict=True,
        ):
            x, y, right, bottom = box
            w, h = original["size"]
            x1, y1, x2, y2 = region
            sides.append(
                {
                    "key": original["key"],
                    "region": region,
                    "crop": _url(_png(pixels[y:bottom, x:right])),
                    "mark": marked_preview_region(
                        original["url"], [x1 / w, y1 / h, x2 / w, y2 / h]
                    ),
                }
            )
        fields.append({"name": name, "sides": sides})
    template = Engine.get_default().from_string(
        Path(__file__).with_name("form_scans.html").read_text()
    )
    return template.render(
        Context(
            {
                "fields": fields,
                "originals": originals,
                "error": trial["error"],
                "limit": LIMIT,
                "matrix": trial["matrix"].tolist(),
                "marks": trial["marks"],
            },
            use_l10n=False,
        )
    )


if __name__ == "__main__":
    import django

    django.setup()
    print(render_trial())
