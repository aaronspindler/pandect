from django.urls import path

from . import (
    activity,
    brief_history,
    briefs,
    collaboration_views,
    digest_views,
    follow_ups,
    settings_views,
    transfer_views,
    views,
)

app_name = "cases"

urlpatterns = [
    path("", views.case_list, name="case_list"),
    path("new/", views.case_create, name="case_create"),
    path("import/", transfer_views.start_import, name="transfer_import"),
    path("transfers/<uuid:job_id>/", transfer_views.status, name="transfer_status"),
    path(
        "transfers/<uuid:job_id>/upload/",
        transfer_views.upload,
        name="transfer_upload",
    ),
    path(
        "transfers/<uuid:job_id>/upload-chunk/",
        transfer_views.upload_chunk,
        name="transfer_upload_chunk",
    ),
    path(
        "transfers/<uuid:job_id>/unlock/",
        transfer_views.unlock,
        name="transfer_unlock",
    ),
    path(
        "transfers/<uuid:job_id>/confirm/",
        transfer_views.confirm,
        name="transfer_confirm",
    ),
    path(
        "transfers/<uuid:job_id>/acknowledge/",
        transfer_views.acknowledge,
        name="transfer_acknowledge",
    ),
    path(
        "transfers/<uuid:job_id>/cancel/",
        transfer_views.cancel,
        name="transfer_cancel",
    ),
    path(
        "transfers/<uuid:job_id>/retry/",
        transfer_views.retry,
        name="transfer_retry",
    ),
    path(
        "transfers/<uuid:job_id>/download/",
        transfer_views.download,
        name="transfer_download",
    ),
    path("<uuid:case_id>/", views.case_detail, name="case_detail"),
    path("<uuid:case_id>/follow-ups/", follow_ups.index, name="follow_ups"),
    path(
        "<uuid:case_id>/follow-ups/sources/",
        follow_ups.sources,
        name="follow_up_sources",
    ),
    path("<uuid:case_id>/follow-ups/new/", follow_ups.create, name="follow_up_new"),
    path(
        "<uuid:case_id>/follow-ups/original/<str:kind>/<uuid:evidence_id>/",
        follow_ups.original,
        name="follow_up_original",
    ),
    path(
        "<uuid:case_id>/follow-ups/finding/<uuid:result_id>/<int:item_index>/",
        follow_ups.create,
        name="follow_up_finding",
    ),
    path(
        "<uuid:case_id>/follow-ups/<uuid:task_id>/", follow_ups.detail, name="follow_up"
    ),
    path(
        "<uuid:case_id>/follow-ups/<uuid:task_id>/sources/",
        follow_ups.sources,
        name="follow_up_replacement",
    ),
    path(
        "<uuid:case_id>/follow-ups/<uuid:task_id>/resolve/",
        follow_ups.detail,
        {"resolving": True},
        name="follow_up_resolve",
    ),
    path("<uuid:case_id>/digests/", digest_views.index, name="digests"),
    path("<uuid:case_id>/digests/new/", digest_views.offer, name="digest_setup"),
    path(
        "<uuid:case_id>/digests/offer/<uuid:membership_id>/",
        digest_views.offer,
        name="digest_offer",
    ),
    path(
        "<uuid:case_id>/digests/manage/<uuid:subscription_id>/",
        digest_views.action,
        name="digest_action",
    ),
    path(
        "<uuid:case_id>/digests/<uuid:digest_id>/", digest_views.detail, name="digest"
    ),
    path("<uuid:case_id>/briefs/", briefs.index, name="briefs"),
    path("<uuid:case_id>/briefs/new/", briefs.edit, name="brief_new"),
    path(
        "<uuid:case_id>/briefs/<uuid:revision_id>/",
        briefs.revision,
        name="brief_revision",
    ),
    path(
        "<uuid:case_id>/briefs/<uuid:revision_id>/history/",
        brief_history.review,
        name="brief_history",
    ),
    path(
        "<uuid:case_id>/briefs/<uuid:revision_id>/revise/",
        briefs.edit,
        name="brief_edit",
    ),
    path(
        "<uuid:case_id>/briefs/<uuid:revision_id>/walkthrough/",
        briefs.walkthrough,
        name="brief_walkthrough",
    ),
    path(
        "<uuid:case_id>/briefs/<uuid:revision_id>/original/<int:slot>/",
        briefs.original,
        name="brief_original",
    ),
    path("<uuid:case_id>/export/", transfer_views.start_export, name="transfer_export"),
    path(
        "<uuid:case_id>/import-receipt/",
        transfer_views.receipt,
        name="transfer_receipt",
    ),
    path("<uuid:case_id>/activity/", activity.status, name="activity"),
    path(
        "<uuid:case_id>/settings/", settings_views.case_settings, name="case_settings"
    ),
    path(
        "<uuid:case_id>/settings/ai-processing/",
        settings_views.case_ai_settings,
        name="case_ai_settings",
    ),
    path(
        "<uuid:case_id>/settings/search-index/delete/",
        settings_views.delete_search_index,
        name="delete_search_index",
    ),
    path(
        "<uuid:case_id>/settings/reporting-timezone/",
        settings_views.case_reporting_timezone,
        name="case_reporting_timezone",
    ),
    path("<uuid:case_id>/delete/", views.case_delete, name="case_delete"),
    path(
        "<uuid:case_id>/invitations/new/",
        collaboration_views.invitation_create,
        name="invitation_create",
    ),
    path(
        "<uuid:case_id>/invitations/<uuid:invitation_id>/edit/",
        collaboration_views.invitation_edit,
        name="invitation_edit",
    ),
    path(
        "<uuid:case_id>/invitations/<uuid:invitation_id>/resend/",
        collaboration_views.invitation_resend,
        name="invitation_resend",
    ),
    path(
        "<uuid:case_id>/invitations/<uuid:invitation_id>/revoke/",
        collaboration_views.invitation_revoke,
        name="invitation_revoke",
    ),
    path(
        "<uuid:case_id>/memberships/<uuid:membership_id>/edit/",
        collaboration_views.membership_edit,
        name="membership_edit",
    ),
    path(
        "<uuid:case_id>/memberships/<uuid:membership_id>/remove/",
        collaboration_views.membership_remove,
        name="membership_remove",
    ),
]
