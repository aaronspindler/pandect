"""Read an explicitly opened document through the bounded parser."""

from datetime import datetime

from django import template
from django.urls import reverse
from django.utils.timezone import localtime

from core.analysis.errors import AnalysisError
from core.evidence.citation_navigation import citation_link
from core.evidence.navigation import reader_location
from core.important.navigation import return_params
from document.analysis.presentation import statement_cell
from document.previews import inspect_document, preview_message
from image.previews import marked_preview_region

register = template.Library()


@register.simple_tag(takes_context=True)
def statement_link(context, cell):
    item = context["item"]
    address = f"{context['result'].pk}.{item['index']}.{cell['object']}"
    page = item["sources"][0]["url"].partition("#")[0]
    origin = context["finding_citation_origin"].partition("#")[0]
    return citation_link(
        f"{page}&statement_cell={address}#document-preview",
        f"{origin}#statement-cell-{cell['object']}",
        context["case"].pk,
        "Back to statement",
    )


@register.inclusion_tag("document/reader.html", takes_context=True)
def document_reader(context, item):
    request = context["request"]
    result = {"item": item, "case": context["case"]}
    query = request.GET.copy()
    query.pop("document_page", None)
    query.pop("statement_cell", None)
    result["first_page_url"] = f"?{query.urlencode()}#document-preview"
    result["page_fields"] = [
        (name, value) for name, values in query.lists() for value in values
    ]
    try:
        number = int(request.GET.get("document_page", "1"))
        if not 1 <= number <= 100:
            raise ValueError
    except ValueError:
        result["error"] = "Choose a document page from 1 to 100."
        result["page_error"] = True
        return result
    coordinates = reader_location(request, "document").dict()
    selected = None
    if "warc_record" in request.GET:
        # Invalid or ambiguous links must never substitute a different capture.
        selected = int(coordinates.pop("warc_record", "0"))
    try:
        parsed = inspect_document(
            item, actor_id=request.user.pk, page=number, warc_record=selected
        )
    except AnalysisError as error:
        result["error"] = preview_message(error)
        result["page_error"] = error.code == "invalid_document_page"
        result["source_problem"] = error.code in {
            "source_unavailable",
            "source_changed",
        }
        return result
    result |= {"preview": parsed, "number": number}
    if parsed["format"] == "WARC":
        coordinates.pop("document_page", None)
        coordinates.pop("statement_cell", None)
        coordinates.update(return_params(request.GET))
        if not context.get("citation_back_url"):
            coordinates.pop("source_return", None)
        result["page_fields"] = coordinates.items()
        if record := parsed.get("record"):
            try:
                result["captured"] = localtime(
                    datetime.fromisoformat(record["captured"])
                )
            except OverflowError:
                # The display zone would put this date outside years 1–9999.
                result["captured"] = None
    elif parsed["format"] == "PDF":
        if address := request.GET.get("statement_cell"):
            cell = statement_cell(context["case"], item, number, address)
            if cell:
                # Keep the preview stroke outside the glyphs. Retain exact bounds.
                left, top, right, bottom = cell["region"]
                result["marked"] = marked_preview_region(
                    reverse(
                        "core:evidence:document_page",
                        args=[item.case_id, item.pk, number],
                    ),
                    [
                        max(0, left - 0.005),
                        max(0, top - 0.005),
                        min(1, right + 0.005),
                        min(1, bottom + 0.005),
                    ],
                )
                result["selection"] = cell["text"]
            if not result.get("marked"):
                result["unavailable"] = True
        for name, candidate in (("previous", number - 1), ("next", number + 1)):
            if 1 <= candidate <= parsed["page_count"]:
                query["document_page"] = candidate
                result[name] = f"?{query.urlencode()}#document-preview"
    return result
