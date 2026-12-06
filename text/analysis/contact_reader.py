"""Prepare one page of a verified case-wide writing comparison."""

from django.core.paginator import Paginator

from core.evidence.queries import scoped_evidence
from core.evidence.source_clocks import attach_message_dates
from people.models import Person
from text.analysis.contact_search_score import (
    AUTHORSHIP_ESTIMATE_REASON,
    STYLE_MATCH_METHOD,
)


def _sample_page(inputs, report, query):
    originals = inputs[: report["sample_messages"]]
    omitted = len(originals) - report["sample_used"]
    # Older runs retained only a total. It identifies individual contributors
    # unambiguously when every selected message (or none of them) contributed.
    if "sample_source_ids" in report:
        used = set(report["sample_source_ids"])
    elif not omitted:
        used = {source["id"] for source in originals}
    elif not report["sample_used"]:
        used = set()
    else:
        used = None
    view = "selected"
    if used is not None:
        show_omitted = bool(
            omitted and (query.get("sample_view") == "omitted" or not used)
        )
        view = "omitted" if show_omitted else "used"
        originals = [
            source for source in originals if (source["id"] in used) != show_omitted
        ]
    return Paginator(originals, 6).get_page(query.get("sample_page")), view, omitted


def _style_match(row, legacy_scale):
    return {
        "style_match": round(100 - row["distance"], 3),
        "style_match_approximate": legacy_scale and not row["distance"],
    }


def contact_search_report(case, inputs, report, query, *, scope):
    ranked = report["ranked"]
    closest = ranked[0] if ranked else None
    legacy_style_scale = report.get("style_match_method") != STYLE_MATCH_METHOD
    ranked_page = Paginator(ranked, 25).get_page(query.get("writer_page"))
    excluded_page = Paginator(report["excluded"], 25).get_page(
        query.get("excluded_page")
    )
    ruled_out = Paginator(scope.get("ruled_out_ids", []), 25).get_page(
        query.get("ruled_out_page")
    )
    sample_page, sample_view, omitted = _sample_page(inputs, report, query)
    person_ids = {row["person_id"] for row in [*ranked_page, *excluded_page]}
    person_ids.update(ruled_out)
    if closest:
        person_ids.add(closest["person_id"])
    people = {
        str(person.pk): person
        for person in Person.objects.filter(case=case, pk__in=person_ids)
    }
    example_ids = {ref for row in ranked_page for ref in row["source_ids"]}
    by_ref = {
        source["id"]: source["evidence_id"]
        for source in inputs
        if source["id"] in example_ids and source["kind"] == "text-message"
    }
    visible_ids = set(by_ref.values()) | {
        source["evidence_id"] for source in sample_page
    }
    messages = {
        str(message.pk): message
        for message in scoped_evidence(case, "text-message")
        .filter(is_archived=False, pk__in=visible_ids)
        .only("pk", "title", "body", "occurred_at")
    }
    sample_page.object_list = [
        messages[source["evidence_id"]]
        for source in sample_page
        if source["evidence_id"] in messages
    ]
    if sample_page:
        attach_message_dates(case, sample_page.object_list)
    ranked_page.object_list = [
        row
        | _style_match(row, legacy_style_scale)
        | {
            "person": people.get(row["person_id"]),
            "examples": [
                messages[by_ref[ref]]
                for ref in row["source_ids"]
                if by_ref.get(ref) in messages
            ],
            "features": list(
                zip(
                    report["features"],
                    report["sample_rates"],
                    row["rates"],
                    strict=True,
                )
            ),
        }
        for row in ranked_page
    ]
    excluded_page.object_list = [
        row | {"person": people.get(row["person_id"])} for row in excluded_page
    ]
    ruled_out.object_list = [people.get(pk) for pk in ruled_out]
    full_sample_tied = report.get("stability", {}).get("full_sample_tied")
    tied_at_saved_precision = (
        full_sample_tied is None
        and len(ranked) > 1
        and ranked[0]["distance"] == ranked[1]["distance"]
    )
    return report | {
        "closest": (
            _style_match(closest, legacy_style_scale)
            | {"person": people.get(closest["person_id"])}
            if closest
            else None
        ),
        "full_sample_tied": full_sample_tied or tied_at_saved_precision,
        "tied_at_saved_precision": tied_at_saved_precision,
        "authorship_estimate_reason": report.get("authorship_estimate", {}).get(
            "reason", AUTHORSHIP_ESTIMATE_REASON
        ),
        "ranked": ranked_page,
        "excluded": excluded_page,
        "ruled_out": ruled_out,
        "sample_page": sample_page,
        "sample_view": sample_view,
        "sample_omitted": omitted,
    }
