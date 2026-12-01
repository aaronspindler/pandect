"""Private screenshot source links for reviewed conversation messages."""

from collections import defaultdict
from uuid import UUID

from django.db.models import F
from django.urls import reverse

from core.evidence.queries import scoped_evidence
from core.evidence.types import KINDS
from image.previews import marked_preview_region
from phone.models import ScreenshotMessageContext, ScreenshotMessageSource


def _source_url(case, kind, source_id, *, region=None):
    return reverse(
        "core:evidence:detail",
        args=(case.pk, kind, source_id),
        query=region,
        fragment="message-region" if region else None,
    )


def attach_screenshot_provenance(case, messages):
    contexts = {
        context.message_id: context
        for context in ScreenshotMessageContext.objects.filter(
            case=case,
            message__case=case,
            message_id__in=[message.pk for message in messages],
        ).select_related("time_set_by__historical_attribution")
    }
    if not contexts:
        return
    sources = defaultdict(list)
    for source in (
        ScreenshotMessageSource.objects.filter(
            case=case,
            message_id__in=contexts,
            image__case=case,
            source_sha256=F("image__sha256"),
        )
        .select_related("image")
        .order_by("position", "pk")
    ):
        source.url = _source_url(
            case, "image", source.image_id, region={"message_region": source.pk}
        )
        sources[source.message_id].append(source)

    time_ids = defaultdict(set)
    for context in contexts.values():
        if context.time_source_id and context.time_source_kind in KINDS:
            time_ids[context.time_source_kind].add(context.time_source_id)
    time_sources = {
        kind: scoped_evidence(case, kind)
        .only("title", "sha256", "is_archived")
        .in_bulk(ids)
        for kind, ids in time_ids.items()
    }
    for message in messages:
        if context := contexts.get(message.pk):
            message.screenshot_provenance = context
            message.screenshot_images = sources[message.pk]
            kind = context.time_source_kind
            source = time_sources.get(kind, {}).get(context.time_source_id)
            if source and source.sha256 == context.time_source_sha256:
                region = (
                    {"message_time_region": context.pk}
                    if kind == "image" and context.time_region
                    else None
                )
                context.sent_time_source = source
                context.sent_time_source_url = _source_url(
                    case, kind, source.pk, region=region
                )


def screenshot_region(case, image, *, message_id=None, time_id=None):
    try:
        source_id = UUID(message_id or time_id)
    except ValueError, TypeError, AttributeError:
        return None
    if message_id:
        region = (
            ScreenshotMessageSource.objects.filter(
                pk=source_id,
                case=case,
                message__case=case,
                image=image,
                source_sha256=image.sha256,
            )
            .values_list("region", flat=True)
            .first()
        )
    else:
        region = (
            ScreenshotMessageContext.objects.filter(
                pk=source_id,
                case=case,
                message__case=case,
                time_source_kind="image",
                time_source_id=image.pk,
                time_source_sha256=image.sha256,
            )
            .values_list("time_region", flat=True)
            .first()
        )
    return marked_preview_region(
        reverse("core:evidence:preview", args=(case.pk, "image", image.pk)), region
    )
