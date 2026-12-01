from django import template

register = template.Library()


@register.filter
def history_name(actor, case):
    if not actor or not case:
        return ""
    return actor.history_display_name(case)
