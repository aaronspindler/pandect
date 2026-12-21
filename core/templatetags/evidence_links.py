from django import template

from core.evidence.citation_navigation import citation_link
from core.evidence.types import KIND_ICONS

register = template.Library()
register.simple_tag(citation_link)


@register.filter
def evidence_icon(kind):
    return KIND_ICONS.get(kind, "file-text")
