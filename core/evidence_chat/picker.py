"""Page through local evidence choices without querying hosted search."""

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import F

from core.analysis.catalogue import finding_rows
from core.analysis.navigation import run_url
from phone.saved_sessions import distinct_sessions, saved_row

from . import corpus, selected

PAGE_SIZE = 6


def choices(data):
    result = []
    for token in data.getlist("choice"):
        if token.startswith("session:") and token.count(":") == 1:
            first = data.get("first-" + token, "")
            last = data.get("last-" + token, "")
            token = f"{token}:{first}:{last}"
        result.append(token)
    return result


def _documents(case, number):
    rows = (
        selected.documents(case)
        .values(
            "result_id",
            "evidence_id",
            "title",
            "result__created_at",
            "result__run_id",
            "result__run__operation",
            "result__run__status",
        )
        .order_by("-result__created_at", "result_id", "evidence_id")
        .distinct()
    )
    page = Paginator(rows, PAGE_SIZE).get_page(number)
    page.object_list = [
        {
            "token": f"document:{row['result_id']}:{row['evidence_id']}",
            "label": row["title"],
            "detail": "OCR"
            if row["result__run__operation"] == "ocr"
            else "Extracted text",
            "date": row["result__created_at"],
            "partial": row["result__run__status"] == "partial",
            "url": run_url(case.pk, row["result__run_id"]),
        }
        for row in page
    ]
    return page


def _sessions(case, number):
    rows = (
        distinct_sessions(selected.sessions(case))
        .select_related("grouping__first_person", "grouping__second_person")
        .order_by("-first_at", "pk")
    )
    page = Paginator(rows, PAGE_SIZE).get_page(number)
    page.object_list = [
        {
            "token": f"session:{row.pk}",
            "label": f"{row.grouping.first_person} and {row.grouping.second_person}",
            "detail": "1 message"
            if row.message_count == 1
            else f"{row.message_count} messages",
            "date": row.first_at,
            "url": saved_row(row)["url"],
            "count": row.message_count,
        }
        for row in page
    ]
    return page


def _findings(case, number):
    rows = (
        corpus.rows(case, "finding", "", False)
        .annotate(run_id=F("result__run_id"), excerpt=F("preview"))
        .order_by("-result__created_at", "result_id", "item_index")
    )
    page = Paginator(rows, PAGE_SIZE).get_page(number)
    findings = {item.pk: item for item in page}
    choices = []
    for row in finding_rows(case, page):
        item = findings[row["id"]]
        choice = {"token": f"finding:{item.pk}", "label": row["label"]}
        choices.append(choice)
        if row["unavailable"]:
            choice["disabled"] = True
            continue
        suggestion = corpus.suggested_finding(item)
        origin = "AI suggestion" if suggestion else "Derived finding"
        if item.result.run.operation == "geocode_locations":
            origin = "Address estimate"
        choice.update(
            label=f"{origin} · {row['label']}",
            ai_suggestion=suggestion,
            detail=row["preview"] or row["method"],
            date=item.result.created_at,
            partial=row["partial"],
            source_title=row["sources"][0]["title"],
            more_sources=row["more_source_count"],
            version=str(item.pk)[:8],
            url=row["url"],
        )
    page.object_list = choices
    return page


def pages(case, data, tokens):
    """Keep checked choices and unfinished range edits during local paging."""
    remaining = dict.fromkeys(tokens)
    groups = []
    for key, name, load in (
        ("documents", "Document extractions", _documents),
        ("sessions", "Saved sessions", _sessions),
        ("findings", "Findings", _findings),
    ):
        page = load(case, data.get(key, data.get(key + "_page", 1)))
        for row in page:
            token = row["token"]
            if "count" in row:
                row["first"] = data.get("first-" + token, 1)
                row["last"] = data.get("last-" + token, row["count"])
                for choice in remaining:
                    if choice.startswith(token + ":") and choice.count(":") == 3:
                        row["first"], row["last"] = choice.split(":")[2:]
                        token = choice
                        break
            if token in remaining and not row.get("disabled"):
                row["checked"] = True
                remaining.pop(token)
        groups.append({"key": key, "name": name, "page": page})
    retained = []
    for token in remaining:
        if len(remaining) > selected.MAX_CHOICES:
            retained.append({"token": token, "label": "Choice from another page"})
            continue
        try:
            retained.extend(selected.resolve(case, [token]).rows)
        except ValidationError:
            retained.append({"token": token, "label": "Unavailable choice"})
    return groups, retained
