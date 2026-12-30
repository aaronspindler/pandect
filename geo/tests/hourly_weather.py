"""Fixed, offline Ontario trial. Only a station identifier and an hour go in a URL."""

import math
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from geo.coordinates import coordinate, distance_m

CLAIM = datetime(2024, 1, 1, 12, 7, tzinfo=UTC)
VENUE = (48.43, -89.19)  # Fictional outdoor stage, independent of the Toronto clock.
STATIONS = (
    {
        "id": "6049443",
        "stn": 4061,
        "has_hourly_data": "N",
        "first": "1994-02-01 02:00:00",
        "last": "2026-12-27 12:30:09",
        "name": "WELCOME ISLAND (AUT)",
        "point": (48.369485, -89.119559),
        "retrieved": "2026-12-30T01:53:11.805922Z",
        "source": "https://api.weather.gc.ca/collections/climate-stations/items?f=json&limit=1&CLIMATE_IDENTIFIER=6049443",
    },
    {
        "id": "6048262",
        "stn": 50132,
        "has_hourly_data": "Y",
        "first": "2012-04-12 14:00:00",
        "last": "2026-12-27 12:30:09",
        "name": "THUNDER BAY",
        "point": (48.372, -89.3217),
        "retrieved": "2026-12-30T01:53:13.118752Z",
        "source": "https://api.weather.gc.ca/collections/climate-stations/items?f=json&limit=1&CLIMATE_IDENTIFIER=6048262",
    },
)
CREDIT = "Data Source: Environment and Climate Change Canada and NAV CANADA"
LICENCE = "https://eccc-msc.github.io/open-data/en/licence/"
HOURLY = "https://api.weather.gc.ca/collections/climate-hourly/items"


def nearby(venue, stations):
    """Rank only the supplied catalogue points, without choosing a provider."""
    return sorted(
        [s | {"distance_m": distance_m(venue, s["point"])} for s in stations],
        key=lambda s: s["distance_m"],
    )


def hour_request(station, hour):
    if hour.utcoffset() != timedelta(0) or any(
        (hour.minute, hour.second, hour.microsecond)
    ):
        raise ValueError("Choose an exact UTC hour.")
    return (
        HOURLY
        + "?"
        + urlencode(
            dict(
                f="json",
                limit=1,
                CLIMATE_IDENTIFIER=station["id"],
                UTC_DATE=hour.strftime("%Y-%m-%dT%H:%M:%S"),
            )
        )
    )


def assess(station, hour, response, venue, claim, *, retrieved, request=None):
    """One requested hour, one record. A failed check supplies no readings."""
    expected = {
        "station": station["id"],
        "utc": hour.isoformat(),
        "request": request or hour_request(station, hour),
        "retrieved": retrieved,
    }
    if not isinstance(response, dict):
        return expected | {"issue": "No response"}
    counts = (response.get("numberMatched"), response.get("numberReturned"))
    if not all(type(n) is int for n in counts):
        return expected | {"issue": "Missing or invalid counts"}
    if counts == (0, 0) and response.get("features") == []:
        return expected | {"issue": "No observation"}
    if counts != (1, 1):
        return expected | {"issue": "Incomplete or duplicate response"}
    try:
        (feature,) = response["features"]
        row = feature["properties"]
        if (
            row["CLIMATE_IDENTIFIER"] != station["id"]
            or row["STN_ID"] != station["stn"]
            or row["STATION_NAME"] != station["name"]
        ):
            return expected | {"issue": "Different station"}
        if row["UTC_DATE"] != hour.strftime("%Y-%m-%dT%H:%M:%S"):
            return expected | {
                "issue": "Different UTC hour",
                "reported_utc": row["UTC_DATE"],
            }
        lon, lat = feature["geometry"]["coordinates"]
        point = coordinate(lat, lon)
        if (
            feature["geometry"]["type"] != "Point"
            or row["ID"] != feature["id"]
            or not isinstance(row["ID"], str)
            or not row["ID"].startswith(station["id"] + ".")
            or not isinstance(row["LOCAL_DATE"], str)
        ):
            return expected | {"issue": "Inconsistent station record"}
        datetime.strptime(row["LOCAL_DATE"], "%Y-%m-%d %H:%M:%S")
        for key in ("FLAG", "TEMP_FLAG", "PRECIP_AMOUNT_FLAG", "WEATHER_ENG_DESC"):
            if row[key] is not None and not isinstance(row[key], str):
                raise ValueError
        for key in ("TEMP", "PRECIP_AMOUNT"):
            value = row[key]
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value)
            ):
                raise ValueError
        if row["PRECIP_AMOUNT"] is not None and row["PRECIP_AMOUNT"] < 0:
            raise ValueError
        return expected | {
            "id": row["ID"],
            "reported_utc": row["UTC_DATE"],
            "local": row["LOCAL_DATE"],
            "civil": hour.astimezone(ZoneInfo("America/Toronto")).isoformat(),
            "point": point,
            "distance_m": distance_m(venue, point),
            "minutes": None if claim is None else (hour - claim).total_seconds() / 60,
            "temperature": row["TEMP"],
            "temperature_flag": row["TEMP_FLAG"],
            "precipitation": row["PRECIP_AMOUNT"],
            "precipitation_flag": row["PRECIP_AMOUNT_FLAG"],
            "weather": row["WEATHER_ENG_DESC"],
            "flag": row["FLAG"],
        }
    except ValueError, KeyError, TypeError, OverflowError:
        return expected | {"issue": "Incomplete observation"}


def nearest(rows):
    available = [r for r in rows if r.get("minutes") is not None]
    difference = min((abs(r["minutes"]) for r in available), default=None)
    return [r for r in available if abs(r["minutes"]) == difference]


def fixture(hour, *, summer=False):
    """Generate only the fields checked against the public example on 30 Dec 2026."""
    day = "2024-07-01" if summer else "2024-01-01"
    local = hour - 5  # Supplied station label is standard time even in July.
    ref = f"6049443.2024.{7 if summer else 1}.1.{local}"
    temperature = 14.1 if summer else {11: -9.4, 12: -8.8, 13: -8.6, 17: -6.3}[hour]
    return {
        "numberMatched": 1,
        "numberReturned": 1,
        "features": [
            {
                "id": ref,
                "geometry": {
                    "type": "Point",
                    "coordinates": [-89.11944444444444, 48.369166666666665],
                },
                "properties": {
                    "ID": ref,
                    "CLIMATE_IDENTIFIER": "6049443",
                    "STN_ID": 4061,
                    "STATION_NAME": "WELCOME ISLAND (AUT)",
                    "LOCAL_DATE": f"{day} {local:02}:00:00",
                    "UTC_DATE": f"{day}T{hour:02}:00:00",
                    "TEMP": temperature,
                    "TEMP_FLAG": None,
                    "PRECIP_AMOUNT": 0 if summer else None,
                    "PRECIP_AMOUNT_FLAG": None,
                    "WEATHER_ENG_DESC": "NA",
                    "FLAG": None,
                },
            }
        ],
    }


def example():
    station = STATIONS[0]  # Deliberate choice for the supplied example.
    centre = CLAIM.replace(minute=0)
    summer = centre.replace(month=7)
    hours = [
        assess(
            station, centre.replace(hour=h), fixture(h), VENUE, CLAIM, retrieved=stamp
        )
        for h, stamp in (
            (11, "2026-12-30T01:53:35.147590Z"),
            (12, "2026-12-30T01:51:01.122685Z"),
            (13, "2026-12-30T01:53:36.465392Z"),
        )
    ]
    return {
        "claim": CLAIM.isoformat(),
        "venue": VENUE,
        "method": "ECCC GeoMet climate-hourly, exact UTC replay v1",
        "distance_unit": "m",
        "stations": nearby(VENUE, STATIONS),
        "chosen": station,
        "hours": hours,
        "nearest": [r["id"] for r in nearest(hours)],
        "units": {
            "temperature": "°C",
            "precipitation": "mm",
            "minutes": "observation minus claim",
        },
        "shifted": assess(
            station,
            centre,
            fixture(17),
            VENUE,
            CLAIM,
            retrieved="2026-12-30T01:50:59.808774Z",
            request=HOURLY + "?f=json&limit=1&CLIMATE_IDENTIFIER=6049443"
            "&datetime=2024-01-01T12%3A00%3A00Z",
        ),
        "gap": assess(
            station,
            centre.replace(year=1993),
            {"numberMatched": 0, "numberReturned": 0, "features": []},
            VENUE,
            CLAIM,
            retrieved="2026-12-30T01:53:37.770098Z",
        ),
        "summer": assess(
            station,
            summer,
            fixture(12, summer=True),
            VENUE,
            None,  # Independent summer control, outside the claim window.
            retrieved="2026-12-30T01:53:39.072088Z",
        ),
        "credit": CREDIT,
        "licence": LICENCE,
        "notice": (
            "Contains information licenced under the Data Server End-use Licence "
            "of Environment and Climate Change Canada."
        ),
    }
