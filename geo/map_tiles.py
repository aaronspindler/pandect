"""Authorize browser tile destinations for the current case and each tile."""

from django.conf import settings
from django.http import Http404, HttpResponseRedirect
from django.urls import reverse
from django.views.decorators.http import require_safe

from cases.permissions import get_case
from config.access import product_login_required
from core.analysis.execution import (
    MAP_TILES,
    case_execution_grant,
    configured_map_tiles,
)

MAX_TILE_ZOOM = 19


def case_tile_url(request, case):
    execution = configured_map_tiles()
    grant = case_execution_grant(case, MAP_TILES, execution)
    if not grant:
        return ""
    request.map_tile_origin = settings.PANDECT_MAP_TILE_ORIGIN
    path = reverse("geo:map_tile", args=(case.pk, grant["revision"]))
    return path + "?z={z}&x={x}&y={y}"


def map_tile_context(request, case):
    url = case_tile_url(request, case)
    approval_required = bool(not url and configured_map_tiles())
    return {
        "tile_url": url,
        "tile_attribution": settings.PANDECT_MAP_TILE_ATTRIBUTION if url else "",
        "tile_approval_required": approval_required,
        "tile_approval_url": reverse(
            "cases:case_settings",
            args=(case.pk,),
            query={"destinations": "1"},
            fragment="tile-approval-heading",
        )
        if approval_required
        else "",
        "tile_status": (
            "The background map provider needs case owner approval."
            if approval_required
            else "Background maps are disabled on this installation."
        ),
    }


@product_login_required
@require_safe
def map_tile(request, case_id, grant_revision):
    case = get_case(request.user, case_id)
    execution = configured_map_tiles()
    if not case_execution_grant(
        case, MAP_TILES, execution, revision=str(grant_revision)
    ):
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
    target = execution["url"]
    for key, value in (("z", zoom), ("x", x), ("y", y)):
        target = target.replace("{" + key + "}", str(value))
    return HttpResponseRedirect(target, headers={"Referrer-Policy": "origin"})
