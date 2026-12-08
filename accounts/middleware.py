"""Use the account preference or this browser's timezone for each request."""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone

from request_activity.middleware import identify_request


class TimezoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        identify_request(request, request.user)
        name = (
            request.user.timezone if request.user.is_authenticated else ""
        ) or request.COOKIES.get("pandect_timezone", "")
        try:
            zone = ZoneInfo(name) if name and len(name) <= 100 else None
        except ZoneInfoNotFoundError, ValueError:
            zone = None
        # Restore the previous context even when rendering raises an exception.
        with timezone.override(zone):
            response = self.get_response(request)
        # A successful sign-in authenticates an initially anonymous request.
        identify_request(request, request.user)
        return response
