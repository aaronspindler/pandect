"""Keep toolbar diagnostics within the request that produced them."""

import os

from debug_toolbar.middleware import show_toolbar as internal_toolbar
from debug_toolbar.middleware import show_toolbar_with_docker
from debug_toolbar.panels.sql import SQLPanel
from debug_toolbar.store import BaseStore
from django.urls import Resolver404, resolve


def show_toolbar(request):
    # The recovery code appears once in the export response and the unlock form
    # submits it separately. Do not instrument either action.
    if request.method == "POST" and request.path_info.endswith(
        ("/export/", "/unlock/")
    ):
        try:
            route = resolve(request.path_info)
        except Resolver404:
            pass
        else:
            if route.view_name in {"cases:transfer_export", "cases:transfer_unlock"}:
                return False
    if os.environ.get("DJANGO_DEBUG_TOOLBAR_DOCKER") == "true":
        return show_toolbar_with_docker(request)
    return internal_toolbar(request)


class CurrentRequestStore(BaseStore):
    """Render inline from panel stats without retaining diagnostic snapshots."""

    @classmethod
    def exists(cls, request_id):
        return False

    @classmethod
    def set(cls, request_id):
        pass

    @classmethod
    def save_panel(cls, request_id, panel_id, data=None):
        pass


class CurrentRequestSQLPanel(SQLPanel):
    @classmethod
    def get_urls(cls):
        return []

    def generate_stats(self, request, response):
        super().generate_stats(request, response)
        for query in self.get_stats()["queries"]:
            # The SQL template hides replay controls when params is None.
            query["params"] = None
