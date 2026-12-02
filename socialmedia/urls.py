from django.urls import path

from socialmedia import sherlock_views, views

app_name = "socialmedia"
urlpatterns = [
    path(
        "<uuid:person_id>/social-accounts/new/",
        views.social_account_save,
        name="social_account_create",
    ),
    path(
        "<uuid:person_id>/social-accounts/<uuid:account_id>/edit/",
        views.social_account_save,
        name="social_account_edit",
    ),
    path(
        "<uuid:person_id>/social-accounts/<uuid:account_id>/delete/",
        views.social_account_delete,
        name="social_account_delete",
    ),
    path(
        "<uuid:person_id>/social-accounts/sherlock/",
        sherlock_views.scan_list,
        name="sherlock_scans",
    ),
    path(
        "<uuid:person_id>/social-accounts/sherlock/<uuid:scan_id>/",
        sherlock_views.scan_detail,
        name="sherlock_scan",
    ),
    path(
        "<uuid:person_id>/social-accounts/sherlock/<uuid:scan_id>/retry/",
        sherlock_views.scan_retry,
        name="sherlock_retry",
    ),
    path(
        "<uuid:person_id>/social-accounts/sherlock/<uuid:scan_id>/<uuid:candidate_id>/review/",
        sherlock_views.candidate_decide,
        name="sherlock_decide",
    ),
    path(
        "<uuid:person_id>/social-accounts/sherlock/<uuid:scan_id>/<uuid:candidate_id>/attach/",
        sherlock_views.candidate_attach,
        name="sherlock_attach",
    ),
    path(
        "<uuid:person_id>/social-accounts/sherlock/<uuid:scan_id>/<uuid:candidate_id>/history/",
        sherlock_views.candidate_history,
        name="sherlock_history",
    ),
]
