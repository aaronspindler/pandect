"""Generated HEIC attribution experiment. No caller-supplied files or app dispatch."""

import json
import shutil
import struct
import subprocess
import tempfile
from datetime import datetime
from hashlib import sha256
from io import BytesIO

from PIL import Image

LIMIT = 64 * 1024
PROFILE = (
    "(version 1) (allow default) (deny network*) (deny file-write*) (deny process-fork)"
)
TAGS = (
    "ExifToolVersion FileType PrimaryItemReference AuxiliaryImageType "
    "Make Model Software Orientation ModifyDate OffsetTime DateTimeOriginal "
    "OffsetTimeOriginal GPSLatitude GPSLongitude Warning Error"
)


def exif(clock="17:56:00", offset="-05:00"):
    tags = Image.Exif()
    tags[271] = "Fictional"
    tags[272] = "Gate 7"
    tags[274] = 1
    tags[305] = "Example 1"
    tags[306] = "2026:12:14 13:00:00"
    tags[34665] = {36867: f"2026:12:13 {clock}", 36880: "+02:00"}
    if offset:
        tags[34665][36881] = offset
    return tags.tobytes()


def still(name):
    import pillow_heif

    alpha = name == "auxiliary"
    mode = "RGBA" if alpha else "RGB"
    photo = pillow_heif.from_pillow(Image.new(mode, (64, 64), (60, 120, 170, 96)))
    if name != "empty":
        photo[0].info["exif"] = exif(offset=None) if name == "local" else exif()
    if name == "conflict":
        photo[0].info["xmp"] = (
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            b'<rdf:Description xmlns:exif="http://ns.adobe.com/exif/1.0/" '
            b'exif:DateTimeOriginal="2026-12-13T18:07:00-05:00"/>'
            b"</rdf:RDF></x:xmpmeta>"
        )
    if alpha or name == "duplicate":
        photo[0].info["metadata"] = [
            {
                "type": "Exif",
                "content_type": "",
                "data": struct.pack(">I", 6) + exif("18:03:00", "+01:00"),
            }
        ]
    if name == "two":
        photo.add_from_pillow(Image.new("RGB", (64, 64), "navy"))
        photo[1].info["exif"] = exif("18:03:00", "+01:00")
    output = BytesIO()
    photo.save(output, save_all=True, quality=55, primary_index=int(name == "two"))
    data = output.getvalue()
    if alpha:
        # Target the second EXIF block at the alpha channel in this writer only.
        link = struct.pack(">4sHHH", b"cdsc", 4, 1, 1)
        if data.count(link) != 1 or struct.pack(">4sHHH", b"auxl", 2, 1, 1) not in data:
            raise ValueError("Unexpected auxiliary layout")
        data = data.replace(link, link[:-1] + b"\x02")
    return data


def single_attachment(data):
    # Only this writer's one-picture, one-EXIF layout. No general file detection.
    primary = struct.pack(">I4sIH", 14, b"pitm", 0, 1)
    reference = struct.pack(">I4sII4sHHH", 26, b"iref", 0, 14, b"cdsc", 2, 1, 1)
    return data.count(primary) == data.count(reference) == 1


def examples():
    linked = still("linked")
    if linked.count(b"iref") != 1 or not single_attachment(linked):
        raise ValueError("Unexpected item layout")
    yield "linked", linked
    # Leave every byte of both the picture and the EXIF unchanged.
    yield "unlinked", linked.replace(b"iref", b"free")
    for name in ("local", "empty", "conflict", "duplicate", "auxiliary", "two"):
        yield name, still(name)
    yield "truncated", linked[:-12]
    padding = LIMIT + 1 - len(linked)
    yield (
        "oversize",
        linked + struct.pack(">I4s", padding, b"free") + bytes(padding - 8),
    )


def read_tags(content):
    if not 0 < len(content) <= LIMIT:
        raise ValueError("Outside the experiment size limit")
    tool = shutil.which("exiftool")
    if not tool:
        raise FileNotFoundError("ExifTool is required for this study")
    with tempfile.TemporaryFile() as output:
        subprocess.run(
            [
                "/usr/bin/sandbox-exec",
                "-p",
                PROFILE,
                tool,
                "-config",
                "",
                "-j",
                "-a",
                "-e",
                "-n",
                "-G0:1:3:4:5:7",
                *("-" + tag for tag in TAGS.split()),
                "-",
            ],
            env={"PATH": "/usr/bin:/bin", "LANG": "C", "TZ": "UTC"},
            input=content,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
        )
        output.seek(0)
        data = output.read(LIMIT + 1)
    if len(data) >= LIMIT:
        raise ValueError("Incomplete reader output")
    (tags,) = json.loads(data)
    return tags


def interpret(tags, *, attached):
    """The link is known from construction. Never infer it from Main or Copy1."""
    if any(k.endswith((":Warning", ":Error")) for k in tags):
        return "inconclusive"
    times = [k for k in tags if k.endswith(":DateTimeOriginal")]
    offsets = [k for k in tags if k.endswith(":OffsetTimeOriginal")]
    if not times:
        return "no capture tag"
    if (
        len(times) != 1
        or len(offsets) > 1
        or not all(key.startswith("EXIF:ExifIFD:Main:") for key in times + offsets)
    ):
        return "inconclusive"
    if not attached:
        return "unattributed"
    try:
        wall = tags[times[0]]
        if not offsets:
            datetime.strptime(wall, "%Y:%m:%d %H:%M:%S")
            return "local time only"
        return datetime.strptime(
            wall + tags[offsets[0]], "%Y:%m:%d %H:%M:%S%z"
        ).isoformat()
    except TypeError, ValueError:
        return "inconclusive"


def trial():
    import pillow_heif

    rows = {}
    for name, data in examples():
        row = rows[name] = {"bytes": len(data), "sha256": sha256(data).hexdigest()}
        if len(data) > LIMIT:
            row["result"] = "size limit"
            continue
        tags = read_tags(data)
        row["tags"] = tags
        row["result"] = interpret(tags, attached=single_attachment(data))
    if (
        rows["linked"]["tags"] != rows["unlinked"]["tags"]
        or rows["linked"]["result"] != "2026-12-13T17:56:00-05:00"
        or rows["unlinked"]["result"] != "unattributed"
    ):
        raise ValueError("The attribution control changed. Reassess the comparison.")
    return {
        "pillow_heif": pillow_heif.__version__,
        "writer": pillow_heif.libheif_info(),
        "examples": rows,
    }


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (LIMIT, LIMIT))
    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    print(json.dumps(trial(), indent=2))
