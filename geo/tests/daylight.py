"""Local daylight study, independent of weather, image parsing and map services."""

import math
import re
from calendar import isleap
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.csv_import import utc_candidates
from geo.coordinates import coordinate


def position(when, point):
    """NOAA general solar position equations, geometric centre, east positive."""
    if when.utcoffset() is None:
        raise ValueError("A solar position needs an unambiguous instant.")
    instant = when.astimezone(UTC)
    latitude, longitude = coordinate(*point)
    lat = math.radians(latitude)
    minutes = instant.hour * 60 + instant.minute + instant.second / 60
    year = 366 if isleap(instant.year) else 365
    gamma = math.tau / year * (instant.timetuple().tm_yday - 1.5 + minutes / 1440)
    cos, sin = math.cos, math.sin
    equation = 229.18 * (
        0.000075
        + 0.001868 * cos(gamma)
        - 0.032077 * sin(gamma)
        - 0.014615 * cos(2 * gamma)
        - 0.040849 * sin(2 * gamma)
    )
    declination = (
        0.006918
        - 0.399912 * cos(gamma)
        + 0.070257 * sin(gamma)
        - 0.006758 * cos(2 * gamma)
        + 0.000907 * sin(2 * gamma)
        - 0.002697 * cos(3 * gamma)
        + 0.00148 * sin(3 * gamma)
    )
    hour = math.radians((minutes + equation) / 4 + longitude - 180)
    east = -cos(declination) * sin(hour)
    north = cos(lat) * sin(declination) - sin(lat) * cos(declination) * cos(hour)
    up = sin(lat) * sin(declination) + cos(lat) * cos(declination) * cos(hour)
    elevation = math.degrees(math.atan2(up, math.hypot(east, north)))
    azimuth = math.degrees(math.atan2(east, north)) % 360
    return elevation, azimuth


def clock(*, literal, day, zone, point, date_source, position_source, minutes):
    """Keep both interpretations and sample each elapsed-minute interval in UTC."""
    if not re.fullmatch(r"(?:0?[1-9]|1[0-2]):[0-5][0-9]", literal):
        raise ValueError("Use a 12-hour reading without AM or PM.")
    if type(minutes) is not int or not 0 <= minutes <= 60:
        raise ValueError("Use an uncertainty from zero to sixty minutes.")
    readings = []
    report = {
        "literal": literal,
        "day": day.isoformat() if day else None,
        "zone": zone,
        "point": point,
        "date_source": date_source,
        "position_source": position_source,
        "minutes": minutes,
        "method": "NOAA fractional year, UTC v1",
        "readings": readings,
    }
    if not all((day, zone, point)) or not all(
        support and support.strip() for support in (date_source, position_source)
    ):
        report["issue"] = (
            "An independently supported date, time zone and position are required."
        )
        return report
    location = coordinate(*point)
    try:
        tz = ZoneInfo(zone)
    except ZoneInfoNotFoundError, ValueError:
        report["issue"] = "Unknown time zone."
        return report
    hour, minute = map(int, literal.split(":"))
    for offset in (0, 12):
        local = datetime.combine(day, time(hour % 12 + offset, minute))
        candidates = utc_candidates(local, tz)
        if not candidates:
            readings.append(
                {
                    "local": local.isoformat(),
                    "issue": "This time does not exist in this zone.",
                }
            )
        for instant in sorted(candidates):
            samples = [
                position(instant + timedelta(minutes=step), location)
                for step in range(-minutes, minutes + 1)
            ]
            elevation, azimuth = samples[minutes]
            values = [e for e, _ in samples]
            readings.append(
                {
                    "local": instant.astimezone(tz).isoformat(),
                    "utc": instant.isoformat().replace("+00:00", "Z"),
                    "elevation": elevation,
                    "azimuth": azimuth,
                    "low": min(values),
                    "high": max(values),
                    "azimuth_endpoints": [samples[0][1], samples[-1][1]],
                }
            )
    return report


def direction(reading, bearing, orientation, blocker=""):
    """Compare a measured true bearing only for a clear, level outdoor scene."""
    if blocker:
        return {"issue": blocker}
    if (
        not orientation
        or not orientation.strip()
        or type(bearing) not in (float, int)
        or not 0 <= bearing < 360
    ):
        return {"issue": "Missing measured shadow or independent orientation"}
    if "issue" in reading or reading["low"] <= 2 or reading["high"] >= 88:
        return {"issue": "Sun below or near the horizon, near overhead or unknown"}
    expected = (reading["azimuth"] + 180) % 360
    return {
        "orientation": orientation,
        "observed": bearing,
        "shadow": expected,
        "difference": abs((bearing - expected + 180) % 360 - 180),
        "shadow_endpoints": [
            (angle + 180) % 360 for angle in reading["azimuth_endpoints"]
        ],
    }
