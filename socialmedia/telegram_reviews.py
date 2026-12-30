"""Read case-local investigator decisions independently of platform identity."""

import re

from django.db.models import Exists, OuterRef, Q

from .models import PublicCapture, TelegramReview
from .telegram import PUBLIC_URL


def decisions(case):
    return TelegramReview.objects.filter(
        case=case, capture__case=case, capture__document__case=case
    ).filter(Q(person=None) | Q(person__case=case))


def person_decisions(person):
    reviews = decisions(person.case)
    newer = reviews.filter(
        capture_id=OuterRef("capture_id"),
        source_row=OuterRef("source_row"),
        revision__gt=OuterRef("revision"),
    )
    return (
        reviews.filter(person=person)
        .select_related("capture__document")
        .annotate(superseded=Exists(newer))
        .order_by("-reviewed_at", "-pk")
    )


def supplied_media(capture, entry):
    """Suggest an existing public capture only with a matching post URL and file."""
    names = {
        path.rsplit("/", 1)[-1]
        for _, path in entry.media
        if not path.startswith("(")
        and not set("\\:").intersection(path)
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    }
    if not names:
        return []
    handle = re.fullmatch(PUBLIC_URL, capture.source_url)[1]
    url = f"https://t.me/{handle}/{entry.data['id']}"
    matches = (
        PublicCapture.objects.filter(case_id=capture.case_id, source_url=url)
        .exclude(pk=capture.pk)
        .filter(
            Q(
                image__case_id=capture.case_id,
                image__original_filename__in=names,
                image__is_archived=False,
            )
            | Q(
                document__case_id=capture.case_id,
                document__original_filename__in=names,
                document__is_archived=False,
            )
        )
        .select_related("document", "image")
        .order_by("-collected_at", "pk")
    )
    return [
        (("image" if item.image_id else "document"), item.image or item.document)
        for item in matches[:11]
    ]
