"""Redirect browser tile requests only while case external services are enabled."""

from urllib.parse import urlsplit
from uuid import uuid5

from django.conf import settings
from django.http import Http404, HttpResponseRedirect
from django.urls import reverse
from django.views.decorators.http import require_safe

from cases.external import external_services_allowed
from cases.permissions import get_case
from config.access import product_login_required

MAX_TILE_ZOOM = 19


def _tile_revision(case, template):
    if template and external_services_allowed(case):
        return uuid5(case.external_ai_revision, template)
    return None


def map_tile_context(request, case):
    template = settings.PANDECT_MAP_TILE_URL
    revision = _tile_revision(case, template)
    url = status = settings_url = ""
    if revision:
        request.map_tile_origin = settings.PANDECT_MAP_TILE_ORIGIN
        url = reverse("geo:map_tile", args=(case.pk, revision)) + "?z={z}&x={x}&y={y}"
    elif not template:
        status = "This installation has no background map provider."
    elif settings.PANDECT_AIRGAP:
        status = "Background maps are unavailable while this installation is offline."
    else:
        status = "Background maps are paused for this case."
        settings_url = reverse(
            "cases:case_settings", args=(case.pk,), fragment="ai-processing"
        )
    return {
        "tile_url": url,
        "tile_host": urlsplit(template).netloc if url else "",
        "tile_attribution": settings.PANDECT_MAP_TILE_ATTRIBUTION if url else "",
        "tile_settings_url": settings_url,
        "tile_status": status,
    }


@product_login_required
@require_safe
def map_tile(request, case_id, revision):
    case = get_case(request.user, case_id)
    target = settings.PANDECT_MAP_TILE_URL
    if _tile_revision(case, target) != revision:
        raise Http404
    parts = [request.GET.get(key, "") for key in ("z", "x", "y")]
    if any(
        len(value) > 6 or not value.isascii() or not value.isdecimal()
        for value in parts
    ):
        raise Http404
    zoom, x, y = map(int, parts)
    if zoom > MAX_TILE_ZOOM or max(x, y) >= 2**zoom:
        raise Http404
    for key, value in (("z", zoom), ("x", x), ("y", y)):
        target = target.replace("{" + key + "}", str(value))
    return HttpResponseRedirect(target, headers={"Referrer-Policy": "origin"})
