"""Application entry points; case and investigation routes are added incrementally."""

from django.apps import apps
from django.contrib import admin
from django.urls import include, path

from accounts.views import AccountEmailView, timezone_settings
from cases.activity import stream_unavailable
from cases.collaboration_views import invitation_accept
from request_activity.views import request_activity, request_detail

from .access import product_login_required
from .views import health, session_check

urlpatterns = [
    path("events/cases/<uuid:case_id>/", stream_unavailable, name="case_events"),
    path("", include("marketing.urls")),
    path("health/", health, name="health"),
    path("accounts/session/", session_check, name="account_session_check"),
    path(
        "cases/session/",
        product_login_required(session_check),
        name="product_session_check",
    ),
    path(
        "admin/session/",
        admin.site.admin_view(session_check),
        name="admin_session_check",
    ),
    path("accounts/email/", AccountEmailView.as_view(), name="account_email"),
    path("accounts/timezone/", timezone_settings, name="account_timezone"),
    path("accounts/", include("allauth.urls")),
    path("cases/", include("cases.urls")),
    path("cases/<uuid:case_id>/people/", include("people.urls")),
    path("cases/<uuid:case_id>/vehicles/", include("vehicle.urls")),
    path("cases/<uuid:case_id>/", include("geo.urls")),
    path("cases/<uuid:case_id>/evidence/", include("phone.urls")),
    path("cases/<uuid:case_id>/people/", include("socialmedia.urls")),
    path("cases/<uuid:case_id>/", include("core.urls")),
    path("invitations/<str:token>/", invitation_accept, name="invitation_accept"),
    path(
        "admin/request-activity/",
        admin.site.admin_view(request_activity),
        name="request_activity",
    ),
    path(
        "admin/request-activity/<uuid:event_id>/",
        admin.site.admin_view(request_detail),
        name="request_activity_detail",
    ),
    path(
        "admin/request-activity/<uuid:event_id>/body/",
        admin.site.admin_view(request_detail),
        {"action": "body"},
        name="request_activity_body",
    ),
    path(
        "admin/request-activity/<uuid:event_id>/delete/",
        admin.site.admin_view(request_detail),
        {"action": "delete"},
        name="request_activity_delete",
    ),
    path("admin/", admin.site.urls),
]

if apps.is_installed("debug_toolbar"):
    from debug_toolbar.toolbar import debug_toolbar_urls

    urlpatterns += debug_toolbar_urls()

handler403 = "config.views.permission_denied"
handler404 = "config.views.not_found"
handler500 = "config.views.server_error"
