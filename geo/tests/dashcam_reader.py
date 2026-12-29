"""Isolated, test-only decoder for the generated single-stream MP4 profile."""

import re
import sys
from base64 import b64encode
from datetime import UTC, datetime
from fractions import Fraction
from hashlib import sha256
from io import BytesIO
from pathlib import Path

FILE_LIMIT = 256 * 1024
FRAME_LIMIT = 24
POINT_LIMIT = 10
TIME_LIMIT = 8000


def require(ok):
    if not ok:
        raise ValueError("Outside the fixture profile")


def boxes(raw, start, stop):
    count = 0
    while start < stop:
        count += 1
        length = int.from_bytes(raw[start : start + 4])
        require(count <= 16 and length >= 8 and start + length <= stop)
        yield raw[start + 4 : start + 8], start + 8, start + length
        start += length


def coordinate(value, direction, latitude):
    deg, directions = (2, ("N", "S")) if latitude else (3, ("E", "W"))
    require(
        re.fullmatch(rf"[0-9]{{{deg + 2}}}\.[0-9]{{4}}", value)
        and direction in directions
    )
    minute = float(value[deg:])
    result = int(value[:deg]) + minute / 60
    require(minute < 60 and result <= (90 if latitude else 180))
    return round(result if direction in ("N", "E") else -result, 8)


def point(line, start, row):
    match = re.fullmatch(rb"\[([0-9]{13})\]\$(GPRMC,[^*\r\n]+)\*([A-F0-9]{2})", line)
    require(match)
    epoch, body, checksum = match.groups()
    calculated = 0
    for byte in body:
        calculated ^= byte
    require(calculated == int(checksum, 16))
    _, clock, fix, lat, ns, lon, ew, _, _, date, _, _, mode = body.decode(
        "ascii"
    ).split(",")
    require(
        re.fullmatch("[0-9]{12}", date + clock)
        and len(date) == 6
        and (fix, mode) in (("A", "A"), ("V", "N"))
    )
    observed = datetime.strptime(
        date[:4] + "20" + date[4:] + clock, "%d%m%Y%H%M%S"
    ).replace(tzinfo=UTC)
    return {
        "row": row,
        "start": start,
        "stop": start + len(line),
        "raw": line.decode("ascii"),
        "device_ms": int(epoch),
        "fix": fix,
        "utc": observed.isoformat(),
        "precision_ms": 1000,
        "lat": coordinate(lat, ns, True) if fix == "A" else None,
        "lon": coordinate(lon, ew, False) if fix == "A" else None,
    }


def track(raw):
    require(raw[4:8] == b"ftyp")
    (free,) = [
        (start, end)
        for kind, start, end in boxes(raw, 0, len(raw))
        if kind == b"free" and end > start
    ]
    model, gps = boxes(raw, *free)
    require(
        model[0] == b"cprt"
        and raw[model[1] : model[2]] == b' {"model":"DR900X Plus","fixture":true}'
    )
    kind, start, end = gps
    require(kind == b"gps " and end - start <= 2048 and raw[end - 3 : end] == b"\r\n\0")
    points = []
    for line in raw[start : end - 3].split(b"\r\n"):
        require(len(points) < POINT_LIMIT and len(line) <= 112)
        points.append(point(line, start, len(points) + 1))
        start += len(line) + 2
    return points


def no_external_file(*args):
    raise ValueError("External media unsupported")


def parse(operation, content, options):
    import av

    require(len(content) <= FILE_LIMIT)
    points = track(content)
    frames = []
    with av.open(
        BytesIO(content),
        format="mov",
        options={
            "enable_drefs": "0",
            "use_absolute_path": "0",
            "protocol_whitelist": "",
        },
        io_open=no_external_file,
    ) as container:
        (stream,) = container.streams
        codec = stream.cctx
        require(
            stream.type == "video"
            and codec.name == "h264"
            and stream.time_base == Fraction(1, 1000)
            and stream.start_time == 0
            and 0 < stream.duration <= TIME_LIMIT
            and 0 < stream.frames <= FRAME_LIMIT
            and (codec.width, codec.height) == (480, 270)
        )
        codec.thread_count = 1
        codec.options = {"err_detect": "explode"}
        end = 0
        for count, packet in enumerate(container.demux(stream), 1):
            require(not packet.is_corrupt and count <= FRAME_LIMIT + 1)
            for frame in packet.decode():
                require(
                    len(frames) < FRAME_LIMIT
                    and not frame.is_corrupt
                    and (frame.width, frame.height) == (480, 270)
                    and frame.time_base == stream.time_base
                    and frame.pts == end
                    and frame.duration > 0
                )
                end += frame.duration
                require(end <= TIME_LIMIT)
                image = frame.to_image()
                # Independent check against the generator's visible binary counter.
                tag = sum(
                    1 << bit
                    for bit in range(5)
                    if image.getpixel((357 + 25 * bit, 17))[0] > 128
                )
                out = BytesIO()
                image.save(out, format="JPEG", quality=88)
                frames.append(
                    {
                        "tag": tag,
                        "pts": frame.pts,
                        "end": end,
                        "rgb_sha256": sha256(image.tobytes()).hexdigest(),
                        "jpeg": b64encode(out.getvalue()).decode(),
                    }
                )
                if options.get("interrupt") and len(frames) == 7:
                    raise SystemExit(1)
        require(len(frames) == stream.frames and end == stream.duration)
        return {
            "sha256": sha256(content).hexdigest(),
            "bytes": len(content),
            "version": f"PyAV {av.__version__} / FFmpeg {av.ffmpeg_version_info}",
            "stream": stream.index,
            "time_base": str(stream.time_base),
            "points": points,
            "frames": frames,
        }


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from core import parsers

    def offline(event, args):
        if event.startswith("socket."):
            raise SystemExit("Network access attempted")

    sys.addaudithook(offline)
    parsers.PARSER_MODULES["geographic_context"] = "geo.tests.dashcam_reader"
    parsers._child()
