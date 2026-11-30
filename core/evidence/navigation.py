"""Keep evidence collection filters through detail and analysis navigation."""

from uuid import UUID

from django.urls import reverse

from core.evidence.types import KINDS


def list_params(request):
    return collection_params(request.GET)


def collection_params(values):
    params = values.copy()
    for key in list(params):
        if (
            key == "view"
            and params.get(key) == "gallery"
            and params.get("type") == "image"
        ):
            continue
        if key not in {"q", "type", "state", "page", "person", "checksum"}:
            del params[key]
    if "q" in params:
        params["q"] = params["q"][:200]
    if "checksum" in params:
        params["checksum"] = params["checksum"][:64]
    return params


def query_suffix(request):
    value = list_params(request).urlencode()
    return f"?{value}" if value else ""


def intake_params(request):
    params = list_params(request)
    kind = request.GET.get("from_kind")
    if kind in KINDS:
        try:
            evidence_id = UUID(request.GET.get("from_evidence", ""))
        except ValueError:
            pass
        else:
            params.update({"from_kind": kind, "from_evidence": str(evidence_id)})
    return params


def import_intake_url(request, case_id):
    return reverse(
        "core:evidence:create",
        args=[case_id],
        query=intake_params(request),
        fragment="import-records-heading",
    )
