"""Carry the entry point separately from the import review’s own filters."""

from django.urls import reverse

from core.evidence.navigation import intake_return_query, intake_return_url
from phone.conversations import conversation_list_page


def import_origin(request, *, uploading=False):
    if request.GET.get("from") == "conversations":
        page = conversation_list_page(request.GET.get("list_page"))
        return {"from": "conversations", "list_page": page}
    return intake_return_query(request.GET, uploading=uploading)


def import_back(request, case_id):
    origin = import_origin(request)
    if "list_page" in origin:
        page = origin["list_page"]
        return {
            "back_url": reverse(
                "phone:conversation_list",
                args=(case_id,),
                query={"page": page} if page > 1 else None,
            ),
            "back_label": "Back to Conversations",
        }
    if "return_intake" in origin:
        return {
            "back_url": intake_return_url(case_id, origin),
            "back_label": "Back to Add evidence",
        }
    return {}
