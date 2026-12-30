"""Fictional public program. No video, remote client or application storage."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from django.template import Context, Engine


class Listing(NamedTuple):
    ref: str
    title: str
    channel: str
    published: datetime


EVENT = datetime.fromisoformat("2027-04-17T20:00:00-04:00")
UPLOAD = datetime.fromisoformat("2027-04-25T08:00:00-04:00")
OBSERVED = datetime.fromisoformat("2027-05-01T12:00:00-04:00")
CUE = 12 * 60 + 40
SUPPLIED = f"https://media.example.test/watch?v=EA17&t={CUE}s"
OTHER = Listing(
    "WK09",
    "Quay lights",
    "West Kayak",
    datetime.fromisoformat("2027-04-17T21:30:00-04:00"),
)
ORGANIZER = Listing(
    "EA17",
    "Quay lights",
    "East Arts",
    datetime.fromisoformat("2027-04-26T13:00:00-04:00"),
)


def trial_page(*, rows=(OTHER, ORGANIZER), until=OBSERVED, now=OBSERVED, failure=""):
    """Exercise a single fixed page. Real search results would never be saved."""
    if failure:
        return failure, ()
    if not timedelta(0) <= now - OBSERVED < timedelta(days=30):
        return "Unusable observation time", ()
    if any(
        not isinstance(row, Listing)
        or not all(row)
        or not isinstance(row.published, datetime)
        or row.published.utcoffset() is None
        for row in rows
    ):
        return "Incomplete page", ()
    start = EVENT.replace(hour=0)
    hits = tuple(row for row in rows if start <= row.published < until)
    return ("" if hits else "No results in this window"), hits


def exercise(*, availability="Public", now=OBSERVED, failure=""):
    """Keep the manual observation separate from the fictional listings."""
    issue, hits = trial_page(now=now, failure=failure)
    if availability != "Public":
        hits = tuple(row for row in hits if row != ORGANIZER)
    context = {
        "issue": issue,
        "upload": UPLOAD,
        "link": SUPPLIED,
        "observation": (
            "The title slide reads “Night ferries” with the Assembly hall code EA-417. "
            "By 12:55 the presenter is comparing evening departures."
        ),
        "event": EVENT,
        "observed": OBSERVED,
        "cue": f"{CUE // 60}:{CUE % 60:02}",
        "availability": availability,
        "listings": hits,
        "organizer": ORGANIZER,
    }
    template = Path(__file__).with_suffix(".html").read_text()
    return Engine().from_string(template).render(Context(context, use_tz=False))


if __name__ == "__main__":
    import django

    django.setup()
    print(exercise())
