from urllib.parse import parse_qs, urlsplit

from django import template
from django.urls import Resolver404, get_script_prefix, resolve, reverse

from core.evidence.citation_navigation import citation_link
from core.evidence.types import CALL_KINDS, KIND_ICONS

register = template.Library()
register.simple_tag(citation_link)


def _cited_original(case, citation):
    """Handoff only resolved case originals, never a reply, annotation or result."""
    url = urlsplit(citation.get("original_url") or citation.get("url") or "")
    prefix = get_script_prefix()
    # Call attachments have independent originals and checksums. The packet
    # picker can only verify the parent call as a separate case record.
    if (
        citation.get("attachment_label")
        or "audio_attachment" in parse_qs(url.query, keep_blank_values=True)
        or url.fragment.startswith("attachment-")
        or url.netloc
        or url.scheme
        or not url.path.startswith(prefix)
    ):
        return ""
    try:
        match = resolve("/" + url.path.removeprefix(prefix))
    except Resolver404:
        return ""
    if match.view_name != "core:evidence:detail" or match.kwargs["case_id"] != case.pk:
        return ""
    # Derived chat material can link only to the call, even for a transcript.
    if match.kwargs["kind"] in CALL_KINDS and citation.get("original_url"):
        return ""
    return match.kwargs


@register.simple_tag
def follow_up_source_url(case, citation):
    if original := _cited_original(case, citation):
        return reverse("cases:follow_up_original", kwargs=original)
    return ""


@register.simple_tag
def brief_source_url(case, citation):
    if not (original := _cited_original(case, citation)):
        return ""
    return reverse(
        "cases:briefs",
        args=[case.pk],
        query={
            "kind": original["kind"],
            "original": original["evidence_id"],
        },
    )


@register.filter
def evidence_icon(kind):
    return KIND_ICONS.get(kind, "file-text")
