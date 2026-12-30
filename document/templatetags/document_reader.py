"""Read an explicitly opened document through the bounded parser."""

import re
from datetime import datetime

from django import template
from django.urls import reverse
from django.utils.timezone import localtime

from core.analysis.errors import AnalysisError
from core.evidence.citation_navigation import citation_link
from core.evidence.navigation import reader_location
from core.evidence.queries import matching_checksum, scoped_evidence
from core.important.navigation import return_params
from document.analysis.presentation import statement_cell
from document.attachment_parser import visible_name
from document.forms import CalendarWindowForm
from document.iped_parser import MAX_FILE, MAX_ROWS
from document.previews import inspect_document, preview_message
from document.travel_parser import LABELS
from image.previews import marked_preview_region

register = template.Library()
register.filter("visible_email_text", visible_name)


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
        "Back to app orders" if item.get("app_orders") else "Back to statement",
    )


@register.simple_tag(takes_context=True)
def travel_link(context, field):
    item = context["item"]
    key = field["field"]
    origin = context["request"].get_full_path()
    return citation_link(
        f"{item['sources'][0]['url']}?travel_field={key}#cited-passage",
        f"{origin}#flight-{item['number']}-{key}",
        context["case"].pk,
        "Back to itineraries",
    )


def _cited_line(item, parsed, number):
    if parsed["format"] == "Email":
        for field in parsed.get("reference_fields", []):
            if field["line_start"] == number:
                return field["raw_header"]
    if (
        parsed["format"] == "UTF-8"
        and item.original_filename.lower().endswith(".csv")
        and "text" in parsed
        and item.byte_size <= MAX_FILE
        and 2 <= number <= MAX_ROWS + 1
    ):
        lines = re.split(r"\r\n|\r|\n", parsed["text"], maxsplit=number)
        if number <= len(lines) and len(lines[number - 1]) <= 32 * 1024:
            return lines[number - 1]


@register.inclusion_tag("document/reader.html", takes_context=True)
def document_reader(context, item):
    request = context["request"]
    result = {"item": item, "case": context["case"]}
    query = request.GET.copy()
    query.pop("document_page", None)
    query.pop("statement_cell", None)
    query.pop("email_part", None)
    email_part = request.GET.get("email_part", "")
    dates = CalendarWindowForm(
        request.GET if query.keys() & CalendarWindowForm.base_fields.keys() else None
    )
    for key in dates.fields:
        query.pop(key, None)
    result["calendar_form"] = dates
    line = request.GET.get("reference_line", "")
    line = int(line) if re.fullmatch("[1-9][0-9]{0,4}", line) else None
    query.pop("reference_line", None)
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
    field = request.GET.get("travel_field")
    try:
        parsed = inspect_document(
            item,
            actor_id=request.user.pk,
            page=number,
            warc_record=selected,
            inventory_only=bool(email_part),
            calendar_window=dates.window(),
            travel=field in LABELS,
            bank_text=request.GET.get("bank_text") == "1",
            reference_line=line if not email_part and field not in LABELS else None,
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
    if line and not email_part and field not in LABELS:
        result.update(
            reference_line=line, reference_text=_cited_line(item, parsed, line)
        )
    if parsed["format"] == "Email" and email_part:
        result["email_part"] = email_part
        result["missing_part"] = not any(
            part["path"] == email_part for part in parsed["email_manifest"]["skipped"]
        )
    elif parsed["format"] == "Email" and field in LABELS:
        result["travel_label"] = LABELS[field]
        if cell := parsed["travel"]["fields"].get(field):
            result["travel_cell"] = cell
            if line := cell.get("line"):
                result["travel_quote"] = (
                    parsed["text"].partition("\n\n")[2].splitlines()[line - 1]
                )
            elif cell.get("header"):
                result["travel_quote"] = f"Date: {cell['value']}"
    if parsed.get("bank"):
        others = (
            scoped_evidence(context["case"], "document")
            .filter(is_archived=False)
            .exclude(pk=item.pk)
        )
        if matching_checksum(others, item.sha256).exists():
            result["copies"] = reverse(
                "core:evidence:list",
                args=[item.case_id],
                query={"checksum": item.sha256},
            )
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
