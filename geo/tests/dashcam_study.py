"""Generated BlackVue-style MP4 and a controlled two-cue comparison, test use only."""

from datetime import UTC, datetime
from fractions import Fraction
from functools import reduce
from io import BytesIO
from operator import xor

# All ground truth comes from the generator. No sensor, private track or tiles.
PTS = (
    0,
    180,
    560,
    900,
    1130,
    1460,
    1660,
    2000,
    2440,
    2680,
    3000,
    5000,
    5350,
    5680,
    6000,
    6250,
    6610,
)
TICK = Fraction(1, 1000)
TRACK = ((0, "A"), (1, "A"), (2, "A"), (4, "A"), (5, "V"), (6, "A"))


def sentence(second, status):
    epoch = int(datetime(2026, 2, 9, 12, 0, second + 7, tzinfo=UTC).timestamp() * 1000)
    lat = f"0006.{6 * second:04d}"
    lon = f"00006.{120 - 12 * second:04d}"
    mode = "A" if status == "A" else "N"
    body = (
        f"GPRMC,1200{second:02d},{status},{lat},N,{lon},W,4.8,63.4,090226,,,{mode}"
    ).encode()
    return f"[{epoch}]$".encode() + body + f"*{reduce(xor, body):02X}\r\n".encode()


def box(kind, data):
    return (len(data) + 8).to_bytes(4) + kind + data


def scene(index, pts):
    """Draw a fictional test lane, visible clock, cue and five-bit frame counter."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (480, 270), "#badcea")
    draw = ImageDraw.Draw(image)
    draw.polygon(
        [(0, 124), (88, 62), (188, 120), (320, 70), (480, 116), (480, 149), (0, 149)],
        "#728e9e",
    )
    draw.rectangle((0, 131, 480, 270), "#748c64")
    draw.polygon([(215, 131), (265, 131), (465, 270), (15, 270)], "#394956")
    for x, y in [(35, 80), (419, 98), (120, 104)]:
        draw.rectangle((x - 3, y, x + 3, 144), "#534339")
        draw.ellipse((x - 23, y - 21, x + 23, y + 24), "#325d51")
    for step in range(5):
        depth = ((step + pts / 1350) % 5) / 5
        y = 131 + int(139 * depth**2)
        w = 1 + round(depth * 3)
        draw.rectangle((240 - w, y, 240 + w, y + int(20 * depth)), "#ffe188")
    for x in (215, 265):
        draw.line((x, 132, 26 if x < 240 else 454, 270), fill="#eef4ec", width=3)
    x = 148 + round(pts * 0.023)
    draw.rectangle((x, 151, x + 57, 174), "#c85032")
    draw.polygon([(x + 5, 151), (x + 16, 138), (x + 45, 138), (x + 52, 151)], "#233c55")
    for wheel in (x + 11, x + 46):
        draw.ellipse((wheel - 6, 168, wheel + 6, 180), "#151d30")
    draw.rectangle((0, 0, 479, 35), "#172533")
    font = ImageFont.load_default(size=19)
    draw.text((10, 5), f"12:00:{7 + pts // 1000:02d} UTC", font=font, fill="white")
    draw.text((186, 5), f"Frame {index:02d}", font=font, fill="white")
    if pts in (0, 6000):
        draw.text(
            (153, 52), "SYNC A" if not pts else "SYNC B", font=font, fill="#151d30"
        )
    for bit in range(5):
        x = 348 + 25 * bit
        draw.rectangle((x, 8, x + 18, 26), "white" if index & 1 << bit else "black")
    draw.text(
        (12, 238),
        "TEST LANE",
        font=font,
        fill="white",
        stroke_width=2,
        stroke_fill="#151d30",
    )
    return image


def movie(pts=PTS, end=7000):
    import av

    out = BytesIO()
    with av.open(
        out, "w", format="mp4", options={"video_track_timescale": "1000"}
    ) as container:
        stream = container.add_stream("libx264", rate=25)
        codec = stream.cctx
        codec.width, codec.height = 480, 270
        codec.pix_fmt = "yuv420p"
        stream.time_base = codec.time_base = TICK
        codec.thread_count = 1
        codec.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "crf": "16",
            "bf": "0",
        }
        durations = {t: stop - t for t, stop in zip(pts, (*pts[1:], end), strict=True)}
        for index, t in enumerate(pts, 1):
            frame = av.VideoFrame.from_image(scene(index, t))
            frame.pts, frame.time_base = t, TICK
            for packet in stream.encode(frame):
                packet.duration = durations[packet.pts]
                container.mux(packet)
        for packet in stream.encode(None):
            packet.duration = durations[packet.pts]
            container.mux(packet)
    return out.getvalue()


def recording(video, track=TRACK):
    model = box(b"cprt", b' {"model":"DR900X Plus","fixture":true}')
    log = b"".join(sentence(*point) for point in track)
    return video + box(b"free", model + box(b"gps ", log + b"\0"))


# A reviewer links each generated sync flash to the start of one GPS second.
# All displayed times are read on the same explicitly selected UTC day.
CUES = ((1, 0, "12:00:07 UTC"), (6, 6000, "12:00:13 UTC"))
PROPOSED_SECONDS = 7
MAX_DWELL_MS = 500


def decode(raw, *, interrupt=False):
    from unittest.mock import patch

    from core import parsers
    from geo.tests import dashcam_reader

    with patch.object(parsers, "__file__", dashcam_reader.__file__):
        return parsers.run_parser(
            "geographic_context", raw, options={"interrupt": interrupt}
        )


def align(result, cues, proposal):
    """Find intervals for supplied rows without changing the observations."""
    from datetime import timedelta
    from itertools import pairwise

    points = result["points"]
    frames = result["frames"]
    instants = [datetime.fromisoformat(p["utc"]) for p in points]
    if (
        len(cues) != 2
        or type(proposal) is not int
        or abs(proposal) >= 86400
        or len(points) < 2
        or (cues[0][0], cues[1][0]) != (1, len(points))
        or any(b <= a for a, b in pairwise(instants))
        or any(b["device_ms"] <= a["device_ms"] for a, b in pairwise(points))
    ):
        return None
    times = {
        frame["pts"] for frame in frames if frame["end"] - frame["pts"] <= MAX_DWELL_MS
    }
    for row, pts, visible in cues:
        recorded = instants[row - 1]
        proposed = recorded + timedelta(seconds=proposal)
        if (
            points[row - 1]["fix"] != "A"
            or pts not in times
            or recorded.date() != instants[0].date()
            or proposed.date() != recorded.date()
            or proposed.strftime("%H:%M:%S UTC") != visible
        ):
            return None
    if instants[-1] - instants[0] != timedelta(milliseconds=cues[1][1] - cues[0][1]):
        return None

    rows = []
    for point, instant in zip(points, instants, strict=True):
        start = cues[0][1] + (instant - instants[0]) // timedelta(milliseconds=1)
        end = start + point["precision_ms"]
        support = [
            frame for frame in frames if frame["pts"] < end and frame["end"] > start
        ]
        if point["fix"] != "A":
            rows.append(point | {"reason": "Void fix"})
        elif (
            not support
            or end > frames[-1]["end"]
            or any(f["end"] - f["pts"] > MAX_DWELL_MS for f in support)
        ):
            rows.append(point | {"reason": "Video coverage gap"})
        else:
            rows.append(point | {"begin": start, "end": end, "frames": support})
    return rows


def review():
    """Render a self-contained rehearsal from generated inputs only."""
    from pathlib import Path

    from django.template import Context, Engine

    result = decode(recording(movie()))
    rows = align(result, CUES, PROPOSED_SECONDS)
    if not rows:
        raise ValueError("Clock link unresolved")
    valid = [p for p in rows if p["fix"] == "A"]
    left = min(p["lon"] for p in valid)
    top = max(p["lat"] for p in valid)
    span = max(p["lon"] for p in valid) - left
    for p in valid:
        p["x"] = round(100 * (p["lon"] - left) / span)
        p["y"] = round(200 * (top - p["lat"]) / span)
    template = Path(__file__).with_name("dashcam_review.html").read_text()
    return (
        Engine()
        .from_string(template)
        .render(
            Context(
                {
                    "clip": result,
                    "rows": rows,
                    "markers": valid,
                    "cues": CUES,
                    "offset": PROPOSED_SECONDS,
                },
                use_l10n=False,
            )
        )
    )


if __name__ == "__main__":
    print(review())
