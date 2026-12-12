"""Native suggestions for sources that require an explicit IANA timezone."""

from zoneinfo import available_timezones

from django import template
from django.utils.html import format_html, format_html_join

register = template.Library()


@register.simple_tag
def timezone_options():
    options = format_html_join(
        "",
        '<option value="{}"></option>',
        ((zone,) for zone in sorted(available_timezones())),
    )
    return format_html('<datalist id="timezones">{}</datalist>', options)
