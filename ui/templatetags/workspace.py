"""Link the investigator's current page to its workspace destination."""

from django import template

register = template.Library()

SHORTCUTS = (
    ("phone:conversation_list", "Conversations", "messages"),
    ("geo:case_map", "Trips", "map"),
    ("core:evidence:list", "Images", "photo"),
    ("core:evidence:chronology", "Chronology", "timeline"),
    ("core:analysis:browse", "Findings", "file-search"),
    ("core:chat:list", "Evidence chat", "message"),
    ("core:important:list", "Important items", "bookmark"),
    ("core:analysis:graph", "Investigation graph", "graph"),
    ("people:list", "People", "users"),
    ("vehicle:list", "Vehicles", "car"),
)


@register.simple_tag
def workspace_shortcuts():
    return SHORTCUTS


@register.simple_tag
def workspace_destination(route, section):
    if not route:
        return ""
    if section in {"processing", "evidence"}:
        return section
    if section == "people":
        return "people:list"
    if section == "images":
        return "core:evidence:list"
    if section == "trips":
        return "geo:case_map"
    if section == "chronology":
        return "core:evidence:chronology"
    if route.namespace == "core:chat":
        return "core:chat:list"
    if route.namespace == "core:important":
        return "core:important:list"
    if route.namespace in {"people", "socialmedia"}:
        return "people:list"
    if route.namespace == "vehicle":
        return "vehicle:list"
    if route.namespace == "phone":
        return "phone:conversation_list"
    if route.namespace == "geo" and route.url_name in {
        "case_map",
        "trip_detail",
        "trip_citation",
        "prepare_trips",
    }:
        return "geo:case_map"
    if route.view_name in {"core:analysis:graph", "core:analysis:graph_handoff"}:
        return "core:analysis:graph"
    if section == "connections" or route.view_name in {
        "core:analysis:browse",
        "core:analysis:detail",
    }:
        return "core:analysis:browse"
    if route.namespace == "core:evidence":
        return "evidence"
    if route.namespace in {"core:search", "cases"}:
        return route.namespace
    return "tools"
