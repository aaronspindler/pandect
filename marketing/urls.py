from django.urls import path

from . import views

app_name = "marketing"
urlpatterns = [
    path("", views.page, name="home"),
    path("evidence/", views.page, name="evidence"),
    path("investigations/", views.page, name="investigations"),
    path("investigations/incidents/", views.page, name="investigation_incidents"),
    path("investigations/osint/", views.page, name="investigation_osint"),
    path(
        "investigations/communications/",
        views.page,
        name="investigation_communications",
    ),
    path(
        "investigations/vehicle-location/",
        views.page,
        name="investigation_vehicle_location",
    ),
    path("examples/safety-hold-notice.pdf", views.safety_notice, name="safety_notice"),
    path("examples/bay-4-packet.html", views.sample_packet, name="sample_packet"),
    path("examples/invitation.pdf", views.safety_notice),
    path("examples/dinner-packet.html", views.sample_packet),
    path("getting-started/", views.page, name="first_case"),
    path("sharing-records/", views.page, name="share_records"),
    *[
        path(f"investigations/{guide['id']}/", views.page, name=name)
        for name, guide in views.INVESTIGATION_GUIDES.items()
    ],
    path("product/", views.product, name="product"),
    path("roadmap/", views.page, name="roadmap"),
    path("trust/", views.page, name="trust"),
    path("self-hosting/", views.page, name="self_hosting"),
    path("robots.txt", views.robots, name="robots"),
    path("sitemap.xml", views.sitemap, name="sitemap"),
    path("sitemap.xml/", views.sitemap_redirect),
]
