from django.urls import path

from . import views

app_name = "working_sets"

urlpatterns = [
    path("", views.index, name="list"),
    path("evidence/<str:kind>/<uuid:evidence_id>/", views.index, name="evidence"),
    path("finding/<uuid:result_id>/<int:item_index>/", views.index, name="finding"),
    path("<uuid:set_id>/", views.detail, name="detail"),
]
