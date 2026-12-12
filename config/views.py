import logging

from django.db import DatabaseError, connection
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .access import wants_json

logger = logging.getLogger("pandect.runtime")


@require_safe
def session_check(request):
    """Let PrivatePageMiddleware return the current marker without rendering a page."""
    return HttpResponse(status=204 if request.user.is_authenticated else 401)


def permission_denied(request, exception=None):
    if wants_json(request):
        return JsonResponse(
            {"code": "permission_denied", "message": "Your case role cannot do this."},
            status=403,
        )
    return render(request, "ui/403.html", status=403)


def not_found(request, exception=None):
    if wants_json(request):
        return JsonResponse(
            {"code": "not_found", "message": "This material is not available to you."},
            status=404,
        )
    return render(request, "ui/404.html", status=404)


def server_error(request):
    return render(request, "ui/500.html", status=500)


@require_safe
@never_cache
def health(request):
    """Report database readiness without exposing configuration or case material."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except DatabaseError as error:
        logger.warning(
            "event=readiness_check_failed dependency=postgresql exception_type=%s",
            type(error).__name__,
        )
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})
