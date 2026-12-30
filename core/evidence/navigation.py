"""Keep evidence collection filters through detail and analysis navigation."""

import re
from urllib.parse import parse_qsl, urlencode
from uuid import UUID

from django.urls import reverse

from audio.navigation import audio_reader_params
from core.evidence.types import CALL_KINDS, KINDS
from document.travel_parser import LABELS as FLIGHT_FIELDS
from document.web_archive import MAX_RECORDS as MAX_WARC_RECORDS
from ui.navigation import PASSAGE_PATTERN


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


def collection_return_params(query):
    """Restore the collection state carried by an Evidence analysis link."""
    encoded = query.get("return_collection")
    if encoded is None or len(encoded) > 3000:
        return None
    try:
        return collection_params(dict(parse_qsl(encoded, max_num_fields=7)))
    except ValueError:
        return None


def query_suffix(request):
    value = list_params(request).urlencode()
    return f"?{value}" if value else ""


def intake_params(request):
    return intake_values(request.GET)


def intake_values(query):
    params = collection_params(query)
    kind = query.get("from_kind")
    if kind in KINDS:
        try:
            evidence_id = UUID(query.get("from_evidence", ""))
        except ValueError:
            pass
        else:
            params.update({"from_kind": kind, "from_evidence": str(evidence_id)})
    return params


def import_intake_url(request, case_id):
    return _intake_url(case_id, intake_params(request))


def intake_return_query(values, *, uploading=False):
    """Keep collection filters separate from import pagination and search."""
    encoded = values.get("return_intake")
    if uploading:
        params = intake_values(values)
        if params or values.get("from") == "intake":
            encoded = urlencode(params)
    if encoded is not None and len(encoded) <= 3000:
        return {"return_intake": encoded}
    return {}


def intake_return_url(case_id, origin):
    try:
        params = dict(parse_qsl(origin["return_intake"], max_num_fields=9))
    except ValueError:
        params = {}
    return _intake_url(case_id, intake_values(params))


def _intake_url(case_id, params):
    return reverse(
        "core:evidence:create",
        args=[case_id],
        query=params,
        fragment="import-records-heading",
    )


def reader_location(request, kind):
    """Keep reader coordinates out of the collection filters and other records."""
    params = list_params(request)
    for key, limit in (
        ("document_page", 100),
        ("reference_line", 65536),
        ("warc_record", MAX_WARC_RECORDS),
        ("source_page", 999999999),
        ("message_source_page", 999999999),
        ("findings_page", 999999999),
        ("results_page", 999999999),
        ("comparison_page", 999999999),
        ("thread_page", 999999999),
        ("reply_page", 999999999),
        ("conversation_list_page", 999999999),
        ("attachment_page", 999999999),
    ):
        value = request.GET.get(key, "")
        if key == "comparison_page" and kind != "image":
            continue
        if (
            key in {"document_page", "reference_line", "warc_record"}
            and kind != "document"
        ):
            continue
        if key == "warc_record" and len(request.GET.getlist(key)) != 1:
            continue
        if (
            len(value) <= 9
            and value.isascii()
            and value.isdecimal()
            and 0 < int(value) <= limit
        ):
            params[key] = value
    if kind == "document" and "calendar_from" in request.GET:
        from document.forms import CalendarWindowForm

        dates = CalendarWindowForm(request.GET)
        if dates.is_valid():
            params.update(
                {key: day.isoformat() for key, day in dates.cleaned_data.items()}
            )
    if kind == "document" and request.GET.get("travel_field") in FLIGHT_FIELDS:
        params["travel_field"] = request.GET["travel_field"]
    if "document_page" in params and re.fullmatch(
        r"[0-9a-f-]{36}\.[0-9]{1,4}\.[0-9]{1,3}", request.GET.get("statement_cell", "")
    ):
        params["statement_cell"] = request.GET["statement_cell"]
    for key in ("source_context", "message_region", "message_time_region"):
        if raw := request.GET.get(key):
            try:
                params[key] = str(UUID(raw))
            except ValueError:
                pass
    passage = request.GET.get("passage", "")
    if kind == "audio" or kind in CALL_KINDS:
        audio = audio_reader_params(request.GET)
        if kind == "audio":
            audio.pop("audio_attachment", None)
        if kind == "audio" or "audio_attachment" in audio:
            params.update(audio)
    if kind in {"text", "text-message"} or "audio_attachment" in params:
        if finding := request.GET.get("cited_finding"):
            try:
                params["cited_finding"] = str(UUID(finding))
            except ValueError:
                pass
        elif re.fullmatch(PASSAGE_PATTERN, passage):
            params["passage"] = passage
    if re.fullmatch(r"[0-9a-f]{64}", request.GET.get("cited_version", "")):
        params["cited_version"] = request.GET["cited_version"]
    token = request.GET.get("source_return", "")
    if token and len(token) <= 8192:
        params["source_return"] = token
    return params
