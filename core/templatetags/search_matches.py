"""Highlight literal matches without trusting any markup from a source or query."""

import re

from django import template
from django.utils.html import format_html

from ui.navigation import PASSAGE_PATTERN

register = template.Library()


@register.filter
def highlight_passage(value, offsets):
    """Mark one exact character range in the authorized original reader."""
    match = re.fullmatch(PASSAGE_PATTERN, offsets or "")
    if not match:
        return value
    start, end = map(int, match.groups())
    if not 0 <= start < end <= len(value):
        return value
    return format_html(
        '{}<mark id="cited-passage" tabindex="-1">{}</mark>{}',
        value[:start],
        value[start:end],
        value[end:],
    )


@register.filter
def highlight_first_match(value, term):
    """Mark one occurrence without expanding large originals into repeated markup."""
    if not value or not term:
        return value
    match = re.search(re.escape(term), value, flags=re.IGNORECASE)
    if match is None:
        return value
    return format_html(
        "{}<mark>{}</mark>{}", value[: match.start()], match[0], value[match.end() :]
    )


@register.simple_tag
def highlight_match(value, offset, term, anchor_id=None):
    """Highlight the literal match that the database located in the preview."""
    if not isinstance(offset, int):
        return value
    end = offset + len(term)
    attributes = (
        format_html(' id="{}" tabindex="-1" data-workspace-anchor-focus', anchor_id)
        if anchor_id
        else ""
    )
    return format_html(
        "{}<mark{}>{}</mark>{}",
        value[:offset],
        attributes,
        value[offset:end],
        value[end:],
    )
