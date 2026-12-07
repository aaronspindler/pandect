from django.urls import path

from people import views
from text.contact_search_views import contact_search
from text.full_writing_views import case_writing_search, inspect_ranked_writer
from text.writer_sequence_views import writer_sequence
from text.writing_match_views import writing_match
from text.writing_views import writing_style
from text.written_communication_views import (
    written_attribution,
    written_attribution_list,
)

app_name = "people"

urlpatterns = [
    path("", views.person_list, name="list"),
    path("new/", views.person_create, name="create"),
    path("compare-writing/", writing_match, name="writing_match"),
    path("compare-writers/", writer_sequence, name="writer_sequence"),
    path("find-similar-writers/", case_writing_search, name="case_writing_search"),
    path(
        "find-similar-writers/<uuid:run_id>/<uuid:person_id>/inspect/",
        inspect_ranked_writer,
        name="inspect_ranked_writer",
    ),
    path(
        "attribute-writing/", written_attribution_list, name="written_attribution_list"
    ),
    path(
        "attribute-writing/<str:kind>/<uuid:source_id>/",
        written_attribution,
        name="written_attribution",
    ),
    path(
        "<uuid:person_id>/find-similar-writers/",
        contact_search,
        name="contact_writing_search",
    ),
    path("<uuid:person_id>/", views.person_detail, name="detail"),
    path("<uuid:person_id>/writing-style/", writing_style, name="writing_style"),
    path("<uuid:person_id>/edit/", views.person_edit, name="edit"),
    path("<uuid:person_id>/delete/", views.person_delete, name="delete"),
]
