"""Compare two originals inside the isolated image decoder."""

import base64
import io

import cv2
import numpy as np
from PIL import Image

from image.parsers import _image

MAX_FEATURES = 1200
MAX_SIDE = 1024


def _hash(gray):
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
    low = cv2.dct(small.astype("float32"))[:8, :8]
    return low > np.median(low)


def _matches(first, second):
    if min(*first.shape, *second.shape) < 64:
        return []
    detector = cv2.ORB_create(nfeatures=MAX_FEATURES)
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    a, b = (detector.detectAndCompute(gray, None) for gray in (first, second))
    if min(len(a[0]), len(b[0])) < 2:
        return []

    def distinctive(left, right):
        return {
            best.queryIdx: best.trainIdx
            for best, other in matcher.knnMatch(
                left[:MAX_FEATURES], right[:MAX_FEATURES], k=2
            )
            if best.distance < 0.75 * other.distance
        }

    reverse = distinctive(b[1], a[1])
    return [
        (a[0][i].pt, b[0][j].pt)
        for i, j in distinctive(a[1], b[1]).items()
        if reverse.get(j) == i
    ]


def _spread(points, gray):
    area = cv2.contourArea(cv2.convexHull(points)) / gray.size
    normalized = points / gray.shape[::-1]
    return {
        "area": round(100 * area, 3),
        "region": normalized.min(axis=0).tolist() + normalized.max(axis=0).tolist(),
    }


def _detail_agreement(first, second, transform):
    # Common headers and footers can surround a completely different design.
    # Compare detail throughout the overlap, excluding the warped boundary.
    size = second.shape[::-1]
    aligned = cv2.warpAffine(first, transform, size)
    mask = cv2.warpAffine(np.ones_like(first), transform, size)
    inside = cv2.erode(mask, np.ones((17, 17), np.uint8)) > 0

    def detail(gray):
        fine = cv2.GaussianBlur(gray, (5, 5), 1).astype("float32")
        return (fine - cv2.GaussianBlur(gray, (17, 17), 3))[inside]

    left, right = detail(aligned), detail(second)
    norm = np.linalg.norm(left) * np.linalg.norm(right)
    return round(float(np.dot(left, right) / norm), 5) if norm else None


def _compare(first, second):
    pairs = _matches(first, second)
    result = {
        "distance": int(np.count_nonzero(_hash(first) != _hash(second))),
        "pairs": len(pairs),
        "consistent": 0,
    }
    if len(pairs) < 3:
        return result
    left, right = np.float32(pairs).transpose(1, 0, 2).copy()
    transform, _ = cv2.estimateAffinePartial2D(
        left, right, method=cv2.RANSAC, ransacReprojThreshold=3, maxIters=1000
    )
    if transform is None or not np.isfinite(transform).all():
        return result
    # Check the refined transform, which may move points over the threshold.
    projected = cv2.transform(left[None, :, :], transform)[0]
    consistent = np.linalg.norm(projected - right, axis=1) <= 3
    result["consistent"] = int(consistent.sum())
    if result["consistent"] >= 3:
        result["spread"] = [
            _spread(left[consistent], first),
            _spread(right[consistent], second),
        ]
        result["agreement"] = _detail_agreement(first, second, transform)
    return result


def parse(operation, content, options):
    cv2.setNumThreads(1)
    cv2.ocl.setUseOpenCL(False)
    boundary = options["first_size"]
    parts = (content[:boundary], content[boundary:])
    images, inputs = [], []
    for part in parts:
        prepared = _image(part, prepare=True, orient=True, max_side=MAX_SIDE)
        if prepared["status"] == "unsupported":
            return prepared
        with Image.open(io.BytesIO(base64.b64decode(prepared["image"]))) as preview:
            images.append(np.asarray(preview.convert("L")))
        inputs.append(
            {
                "Decoded format": prepared["format"],
                "Embedded images": prepared["image_count"],
                "Comparison pixels": [
                    prepared["prepared_width"],
                    prepared["prepared_height"],
                ],
            }
        )
    result = {
        "status": "complete",
        "inputs": inputs,
        "version": (
            f"{prepared['version']}, OpenCV {cv2.__version__}, NumPy {np.__version__}"
        ),
    }
    if parts[0] == parts[1]:
        return result
    # Fit toward the smaller image regardless of selection order.
    reverse = (images[0].size, parts[0]) < (images[1].size, parts[1])
    result.update(_compare(*reversed(images)) if reverse else _compare(*images))
    if reverse and "spread" in result:
        result["spread"].reverse()
    return result
