"""Resolve internal content links through the current Django mount."""

from django import template
from django.urls import reverse

register = template.Library()


@register.simple_tag
def marketing_link(link):
    if "route" in link:
        return reverse(
            link["route"], query=link.get("query"), fragment=link.get("fragment")
        )
    return link["target"]
