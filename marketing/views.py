import json
from datetime import date
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_safe

from core.evidence.packet_output import PacketExhibit, packet_response

from .catalogue import catalogue_context
from .safety_notice import FILENAME as SAFETY_NOTICE_FILENAME
from .safety_notice import safety_notice_pdf

CONTENT = Path(__file__).with_name("content")


def load_content(filename):
    return json.loads((CONTENT / filename).read_text(encoding="utf-8"))


PAGES = load_content("pages.json")
PRACTICAL_GUIDES = load_content("practical-guides.json")
INVESTIGATION_GUIDES = {
    f"guide_{slug.replace('-', '_')}": guide
    for slug, guide in load_content("investigation-guides.json").items()
}
FIGURES = load_content("figures.json")

PUBLIC_PAGES = {
    "home": PAGES["home"],
    "evidence": PAGES["features"],
    "investigations": PAGES["examples"],
    "investigation_communications": PAGES["conversations"],
    "investigation_vehicle_location": PAGES["vehicle-locations"],
    "investigation_incidents": PAGES["incidents"],
    "investigation_osint": PAGES["osint"],
    "trust": PAGES["trust"],
    "roadmap": PAGES["roadmap"],
    "self_hosting": PAGES["self-hosting"],
    "first_case": PRACTICAL_GUIDES["first-case"],
    "share_records": PRACTICAL_GUIDES["share-records"],
    **INVESTIGATION_GUIDES,
}
WALKTHROUGH_FIGURES = {
    "conversations": ["conversations", "screenshot_overlap"],
    "vehicle-locations": ["vehicle_locations"],
    "incidents": ["chronology"],
}


def public_url(name):
    return settings.PANDECT_PUBLIC_ORIGIN + reverse(f"marketing:{name}")


@require_safe
def page(request):
    name = request.resolver_match.url_name
    content = PUBLIC_PAGES[name]
    example_detail = name.startswith("investigation_") or name in INVESTIGATION_GUIDES
    context = {
        "page_copy": content,
        "page_title": content["seo_title"],
        "page_description": content["seo_description"],
        "canonical_url": public_url(name),
        "public_origin": settings.PANDECT_PUBLIC_ORIGIN,
        "figures": FIGURES,
        "example_detail": example_detail,
    }
    if name == "home":
        demos = {item["id"]: item for item in content["sections"]}
        context["demos"] = demos
        demo = demos.get(request.GET.get("example"), demos["conversations"])
        context["active_demo"] = {
            **demo,
            "figure": FIGURES[demo["id"].replace("-", "_")],
        }
        template = "marketing/home.html"
    elif name == "evidence":
        context.update(catalogue_context(request.GET.get("type", "")))
        template = "marketing/evidence.html"
    elif name == "investigations":
        template = "marketing/examples.html"
    else:
        context["walk_figures"] = [
            FIGURES[key] for key in WALKTHROUGH_FIGURES.get(content["id"], [])
        ]
        context["source_rows"] = example_detail or name in (
            "first_case",
            "share_records",
        )
        template = "marketing/story.html"
    return render(request, template, context)


@require_safe
def sample_packet(request):
    packet = PRACTICAL_GUIDES["share-records"]["sample_packet"]
    exhibits = [
        PacketExhibit(
            title=item["title"],
            excerpt=item["excerpt"],
            date=date.fromisoformat(item["date"]) if item["date"] else None,
            kind=item["kind"],
            citation=item["citation"],
        )
        for item in packet["exhibits"]
    ]
    return packet_response(packet["title"], exhibits)


@require_safe
def safety_notice(request):
    disposition = "attachment" if request.GET.get("download") == "1" else "inline"
    return HttpResponse(
        safety_notice_pdf(),
        content_type="application/pdf",
        headers={
            "Content-Disposition": f'{disposition}; filename="{SAFETY_NOTICE_FILENAME}"'
        },
    )


@require_safe
def product(request):
    return redirect("marketing:home", permanent=True)


@require_safe
def sitemap(request):
    return render(
        request,
        "marketing/sitemap.xml",
        {"locations": [public_url(name) for name in PUBLIC_PAGES]},
        content_type="application/xml",
    )


@require_safe
def sitemap_redirect(request):
    return redirect("marketing:sitemap", permanent=True)


@require_safe
def robots(request):
    return HttpResponse(
        f"User-agent: *\nDisallow:\n\nSitemap: {public_url('sitemap')}\n",
        content_type="text/plain",
    )
