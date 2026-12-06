from django.urls import path

from . import views

app_name = "search"
urlpatterns = [
    path("", views.results, name="results"),
    path("suggestions/", views.suggestions, name="suggestions"),
    path("nudge/", views.nudge, name="nudge"),
    path("recheck/", views.recheck, name="recheck"),
    path("retry/", views.retry, name="retry"),
]
