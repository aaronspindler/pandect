"""Detect phone chat bubble fills and sender-marked rows in an oriented preview."""

import base64
import io
from statistics import median

from image.parsers import parse as parse_image

MAX_BUBBLES = 40
MAX_SHEET_BYTES = 1536 * 1024
MAX_SHEET_SIDE = 2048


def _shapes(mask, side, *, outer_limit=0.10, split_header=False):
    import cv2
    import numpy as np

    height, width = mask.shape
    _, components, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    x, _, w, h, area = stats.T
    outer_gap = x if side == "left" else width - x - w
    plausible = np.flatnonzero(
        (outer_gap <= width * outer_limit)
        & (w >= width * 0.05)
        & (w <= width * 0.89)
        & (h >= width * 0.029)
        & (h <= height * 0.50)
        & (area >= w * h * 0.50)
    )
    shapes = []
    for number in plausible:
        x, y, w, h = stats[number, :4].tolist()
        if split_header and y < height * 0.18:
            # A translucent chat header can join otherwise separate left bubbles.
            # Split only where that component leaves a gap near its aligned edge.
            component = components[y : y + h, x : x + w] == number
            inset = min(w // 3, int(width * 0.025))
            strip_width = max(1, int(width * 0.06))
            filled = component[:, inset : inset + strip_width].mean(axis=1) > 0.30
            changes = np.diff(np.pad(filled.astype(np.int8), 1))
            starts = np.flatnonzero(changes == 1)
            ends = np.flatnonzero(changes == -1)
            cuts = [
                int((end + start) // 2)
                for end, start in zip(ends[:-1], starts[1:], strict=True)
                if start - end >= max(3, width * 0.007)
            ]
            if cuts:
                for start, end in zip([0, *cuts], [*cuts, h], strict=True):
                    rows, cols = np.nonzero(component[start:end])
                    if rows.size and end - start >= width * 0.029:
                        shapes.append(
                            (
                                x + int(cols.min()),
                                y + start + int(rows.min()),
                                x + int(cols.max()) + 1,
                                y + start + int(rows.max()) + 1,
                            )
                        )
                continue
        shapes.append((x, y, x + w, y + h))
    return shapes


def _aligned(shapes, side, size):
    width, height = size
    header_limit = height * 0.11
    in_chat = [shape for shape in shapes if shape[1] >= header_limit]
    if not in_chat:
        return [], False
    edge = 0 if side == "left" else 2
    baseline = median(shape[edge] for shape in in_chat)
    aligned = [
        shape
        for shape in shapes
        if abs(shape[edge] - baseline) <= max(3, width * 0.013)
    ]
    return (
        [(shape, side) for shape in aligned if shape[1] >= header_limit],
        any(shape[1] < header_limit for shape in aligned),
    )


def _whatsapp_masks(rgb, background):
    import numpy as np

    low, high = rgb.min(axis=2), rgb.max(axis=2)
    red, green, blue = np.moveaxis(rgb, 2, 0)
    if background.max() <= 65:
        incoming = (low >= background.min() + 13) & (high <= 85) & (high - low <= 27)
        outgoing = (green >= 40) & (green - red >= 26) & (green - blue >= 9)
    else:
        incoming = (low >= 227) & (high - low <= 18)
        outgoing = (green >= 204) & (green - red >= 15) & (green - blue >= 14)
    unlike_wallpaper = np.max(np.abs(rgb - background), axis=2) >= 12
    return incoming & ~outgoing & unlike_wallpaper, outgoing & unlike_wallpaper


def _filled_masks(rgb, background, app):
    import numpy as np

    if app == "whatsapp":
        return _whatsapp_masks(rgb, background)
    brightness = int(np.median(background))
    if not (brightness <= 35 or brightness >= 220):
        return None
    upper, lower = rgb.max(axis=2), rgb.min(axis=2)
    contrast = upper - brightness if brightness <= 35 else brightness - lower
    min_contrast = 18 if brightness <= 35 else 12
    neutral = (upper - lower <= 23) & (contrast >= min_contrast) & (contrast <= 87)
    red, green, blue = np.moveaxis(rgb, 2, 0)
    outgoing = ((blue - red >= 40) & (green - red >= 22) & (blue >= 105)) | (
        (green - red >= 45) & (green - blue >= 32) & (green >= 108)
    )
    if app in {"instagram", "messenger"}:
        outgoing |= (blue >= 100) & (blue - green >= 34) & (blue - red >= 17)
    return neutral, outgoing


def _snapchat_rows(rgb, background):
    import cv2
    import numpy as np

    height, width = rgb.shape[:2]
    if background.max() > 60 and background.min() < 205:
        return [], False
    red, green, blue = np.moveaxis(rgb[:, : width // 6], 2, 0)
    marker = ((red - green >= 36) & (red - blue >= 22)) | (
        (blue - red >= 36) & (blue - green >= 15)
    )
    _, _, components, _ = cv2.connectedComponentsWithStats(marker.astype(np.uint8))
    rows = []
    omitted = False
    for x, y, w, h, area in components[1:].tolist():
        if not (
            w <= width * 0.025
            and width * 0.033 <= h <= height * 0.44
            and h >= w * 3
            and area >= w * h * 0.52
        ):
            continue
        if y < height * 0.11:
            omitted = True
            continue
        # A narrow sender rail gives the vertical extent even when the message
        # has no filled bubble. Recover the body from adjacent non-wallpaper pixels.
        limit = width - int(width * 0.025)
        # Skip JPEG color bleed beside the rail before looking for body pixels.
        body_left = x + w + max(2, width // 120)
        body = rgb[y : y + h, body_left:limit]
        contrast = np.max(np.abs(body - background), axis=2)
        occupied = np.flatnonzero((contrast >= 14).sum(axis=0) >= 2)
        if occupied.size == 0:
            return [], False
        right = min(limit, body_left + int(occupied[-1]) + max(2, width // 100))
        # Sender names and the rail are context. The visible name, rather than
        # an assumed mapping of accent color, determines the attribution.
        rows.append(((x, y, right, y + h), "unknown"))
    if len(rows) < 2:
        return [], False
    baseline = median(rect[0] for rect, _ in rows)
    if any(abs(rect[0] - baseline) > max(3, width * 0.013) for rect, _ in rows):
        return [], False
    return rows, omitted


def _find_bubbles(image, app):
    import cv2
    import numpy as np

    cv2.setNumThreads(1)
    cv2.ocl.setUseOpenCL(False)
    rgb = np.array(image, dtype=np.int16)
    height, width = rgb.shape[:2]
    if not 240 <= width < height:
        return [], False
    side = max(1, width // 50)
    margins = np.concatenate((rgb[:, :side], rgb[:, -side:]), axis=1)
    background = np.median(margins[height // 5 : height * 4 // 5], axis=(0, 1)).astype(
        np.int16
    )
    if app == "snapchat":
        boxes, omitted = _snapchat_rows(rgb, background)
    else:
        boxes, omitted = _filled_bubbles(rgb, background, app, image.size)
    if not boxes:
        return [], False
    ordered = sorted(boxes, key=lambda match: (match[0][1], match[0][0]))
    # Near-edge messages may be cut by the viewport or obscured by chat controls.
    header_limit = 0.20 if app == "imessage" else 0.13
    uncertain_edges = (
        omitted
        or ordered[0][0][1] < height * header_limit
        or ordered[-1][0][3] > height * 0.96
        or len(ordered) > MAX_BUBBLES
    )
    return ordered[:MAX_BUBBLES], uncertain_edges


def _filled_bubbles(rgb, background, app, size):
    masks = _filled_masks(rgb, background, app)
    if masks is None:
        return [], False
    incoming, outgoing = masks
    left_limit = 0.19 if app in {"instagram", "messenger"} else 0.10
    left, left_header = _aligned(
        _shapes(
            incoming, "left", outer_limit=left_limit, split_header=app == "imessage"
        ),
        "left",
        size,
    )
    right, right_header = _aligned(_shapes(outgoing, "right"), "right", size)
    if not left or not right:
        return [], False
    return left + right, left_header or right_header


def _make_sheet(image, boxes):
    from PIL import Image, ImageDraw, ImageFont

    label_width, padding = 44, 8
    columns = 2 if len(boxes) > 5 else 1
    column_width = max(right - left for (left, _, right, _), _ in boxes)
    column_width += label_width + padding * 2
    pairs = [boxes[i : i + columns] for i in range(0, len(boxes), columns)]
    row_heights = [max(b - t for (_, t, _, b), _ in row) + 2 * padding for row in pairs]
    canvas_size = (column_width * columns, sum(row_heights))
    if max(canvas_size) > MAX_SHEET_SIDE * 2:
        return ""
    # Images remain legible at native scale for phone captures. Bound larger sheets.
    sheet = Image.new("RGB", canvas_size, "#e1e6ec")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=22)
    y, number = 0, 1
    for row, height in zip(pairs, row_heights, strict=True):
        for column, (rect, _) in enumerate(row):
            x = column * column_width + padding
            draw.text((x, y + padding), str(number), fill="black", font=font)
            sheet.paste(image.crop(rect), (x + label_width, y + padding))
            number += 1
        y += height
    sheet.thumbnail((MAX_SHEET_SIDE, MAX_SHEET_SIDE))
    encoded = io.BytesIO()
    sheet.save(encoded, format="JPEG", quality=91)
    if len(encoded.getbuffer()) > MAX_SHEET_BYTES:
        return ""
    return base64.b64encode(encoded.getvalue()).decode("ascii")


def parse(_operation, content, options):
    from PIL import Image

    result = parse_image("image_preview", content, {})
    if result["status"] != "complete":
        return result
    result["bubbles"] = []
    with Image.open(io.BytesIO(base64.b64decode(result["image"]))) as image:
        boxes, geometry_partial = _find_bubbles(image, options.get("app", "imessage"))
        if not boxes or not (sheet := _make_sheet(image, boxes)):
            return result
        width, height = image.size
        result.update(
            sheet=sheet,
            geometry_partial=geometry_partial,
            bubbles=[
                {
                    "region": [
                        left / width,
                        top / height,
                        right / width,
                        bottom / height,
                    ],
                    "side": side,
                    "partial": top < height * 0.13 or bottom > height * 0.96,
                }
                for (left, top, right, bottom), side in boxes
            ],
        )
    return result
