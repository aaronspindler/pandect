"""One local QR pass on the same bounded pixels used for the marked preview."""

import base64
import hashlib
import io

from PIL import Image

from core.parser_contract import ParserFailure, valid_region
from image.parsers import _image

MAX_REGIONS = 8
MAX_SIDE = 1024


def parse(operation, content, options):
    import cv2
    import numpy as np

    prepared = _image(content, prepare=True, max_side=MAX_SIDE)
    if prepared["status"] == "unsupported":
        return prepared
    cv2.setNumThreads(1)
    cv2.ocl.setUseOpenCL(False)
    encoded = base64.b64decode(prepared["image"])
    with Image.open(io.BytesIO(encoded)) as preview:
        gray = np.asarray(preview.convert("L"))
    height, width = gray.shape
    detector = cv2.QRCodeDetector()
    found, points = detector.detectMulti(gray)
    regions = []
    if found:
        # Decode each location independently. A damaged neighbor must not shift
        # another value onto the wrong rectangle or combine structured messages.
        ordered = sorted(points, key=lambda quad: quad.min(axis=0).tolist())
        for corners in ordered[:MAX_REGIONS]:
            left, top = corners.min(axis=0).tolist()
            right, bottom = corners.max(axis=0).tolist()
            box = [
                left / width,
                top / height,
                (right + 1) / width,
                (bottom + 1) / height,
            ]
            if not valid_region(box):
                raise ParserFailure("invalid_anchor")
            raw, _ = detector.decodeBytes(gray, corners[None, :, :])
            regions.append({"region": box, "hex": raw.hex()})
    return prepared | {
        "decoder": f"OpenCV {cv2.__version__} QRCodeDetector",
        "preview_sha256": hashlib.sha256(encoded).hexdigest(),
        "detected": len(points) if found else 0,
        "regions": regions,
    }
