from django import template

from core.evidence.citation_navigation import citation_link

register = template.Library()
register.simple_tag(citation_link)
