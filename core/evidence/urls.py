from django.urls import path

from audio.views import play as audio_play
from audio.views import prepare_timeline
from core.evidence import comparison_views, intake_views, record_views, workspace_views
from core.evidence.chronology import chronology
from core.evidence.date_review import date_review
from core.evidence.packet import packet_picker, packet_review
from document.manifest_views import travel_manifest
from document.report_review import assemblyline
from document.views import page as document_page
from image.assignment_views import assignments
from socialmedia import telegram_views

app_name = "evidence"

urlpatterns = [
    path("", workspace_views.evidence_list, name="list"),
    path("new/", intake_views.create, name="create"),
    path("bulk/", intake_views.bulk_create, name="bulk_create"),
    path("chronology/", chronology, name="chronology"),
    path(
        "chronology/comparisons/",
        comparison_views.time_comparisons,
        name="time_comparisons",
    ),
    path(
        "chronology/compare/<uuid:result_id>/",
        comparison_views.compare_times,
        name="compare_times",
    ),
    path(
        "chronology/comparisons/<uuid:comparison_id>/",
        comparison_views.time_comparison,
        name="time_comparison",
    ),
    path(
        "chronology/<uuid:finding_id>/dates/",
        date_review,
        name="date_review",
    ),
    path("image/<uuid:event_id>/assignments/", assignments, name="assignments"),
    path(
        "image/<uuid:event_id>/assignments/<uuid:review_id>/",
        assignments,
        name="assignment_review",
    ),
    path("packet/", packet_picker, name="packet"),
    path("packet/review/", packet_review, name="packet_review"),
    path(
        "document/<uuid:evidence_id>/assemblyline/", assemblyline, name="assemblyline"
    ),
    path(
        "document/<uuid:evidence_id>/pages/<int:page>/",
        document_page,
        name="document_page",
    ),
    path(
        "document/<uuid:evidence_id>/travel-manifest/",
        travel_manifest,
        name="travel_manifest",
    ),
    path(
        "document/<uuid:evidence_id>/telegram/",
        telegram_views.channel,
        name="telegram",
    ),
    path(
        "document/<uuid:evidence_id>/telegram/<int:row>/",
        telegram_views.post,
        name="telegram_post",
    ),
    path("audio/<uuid:evidence_id>/play/", audio_play, name="audio_play"),
    path(
        "<str:kind>/<uuid:evidence_id>/audio-timeline/",
        prepare_timeline,
        name="audio_timeline",
    ),
    path("<str:kind>/<uuid:evidence_id>/", workspace_views.detail, name="detail"),
    path("<str:kind>/<uuid:evidence_id>/edit/", record_views.edit, name="edit"),
    path("<str:kind>/<uuid:evidence_id>/delete/", record_views.delete, name="delete"),
    path(
        "<str:kind>/<uuid:evidence_id>/download/",
        workspace_views.download,
        name="download",
    ),
    path(
        "<str:kind>/<uuid:evidence_id>/preview/",
        workspace_views.preview,
        name="preview",
    ),
    path(
        "<str:kind>/<uuid:evidence_id>/archive/", record_views.archive, name="archive"
    ),
    path(
        "<str:kind>/<uuid:evidence_id>/restore/", record_views.restore, name="restore"
    ),
]
