"""Resolve case-scoped sample and reference links for a saved comparison."""

from uuid import UUID

from django.core.paginator import Paginator

from core.models import AnalysisRun
from people.models import Person
from text.analysis.attributed_sources import source_batches
from text.analysis.authorship_features import METHODS
from text.analysis.full_writing_score import _originals
from text.analysis.full_writing_search import SCOPE_VERSION

WRITERS_PER_PAGE = 25


def _comparison_leaders(comparison, candidates):
    leaders = comparison.get("leaders") if isinstance(comparison, dict) else None
    if not isinstance(leaders, list):
        return ()
    person_ids = []
    for identifier in leaders:
        if not isinstance(identifier, str) or identifier not in candidates:
            continue
        try:
            person_ids.append(str(UUID(identifier)))
        except ValueError:
            continue
    return person_ids


def _method_columns(row):
    scores = row.get("method_scores")
    if not isinstance(scores, dict):
        scores = {}
    return [scores.get(method) for method in METHODS]


def full_writing_report(case, run, scope, report, query):
    ranked = Paginator(report["ranked"], WRITERS_PER_PAGE).get_page(
        query.get("writer_page")
    )
    excluded = Paginator(report["excluded"], 25).get_page(query.get("excluded_page"))
    people_ids = {row["person_id"] for row in (*ranked, *excluded)}
    people_ids.update(scope["ruled_out_ids"])
    leader_ids = _comparison_leaders(report.get("comparison"), scope["candidates"])
    people_ids.update(leader_ids)
    nearest_id = report["nearest_id"]
    if nearest_id:
        people_ids.add(nearest_id)
    disputed = {
        tuple(row["context"])
        for row in run.inputs
        if row["writing_role"] in {"sample", "origin"}
    }
    conversations = {
        context for context in disputed if context[0] in {"direct", "group"}
    }
    direct = ()
    if len(conversations) == 1 and ("unidentified group",) not in disputed:
        (context,) = conversations
        if context[0] == "direct":
            direct = context[1:]
            people_ids.update(direct)
    people = {
        str(person.pk): person
        for person in Person.objects.filter(case=case, pk__in=people_ids)
    }
    example_ids = {identifier for row in ranked for identifier in row["examples"]}
    originals = [row for row in run.inputs if row["id"] in example_ids]
    examples = {
        source.id: source
        for group in source_batches(
            case, {"version": SCOPE_VERSION}, originals, with_content=False
        )
        for source in group
    }
    inspections = {}
    if report.get("inspection_sample_ids") and ranked:
        saved = AnalysisRun.objects.filter(
            case=case,
            operation="pair_authorship",
            parameters__writing_scope__ranking_run_id=str(run.pk),
            parameters__writing_scope__candidate_id__in=[
                row["person_id"] for row in ranked
            ],
        ).values_list("parameters__writing_scope__candidate_id", "pk")
        for person_id, run_id in saved:
            inspections.setdefault(person_id, run_id)
    ranked.object_list = [
        row
        | {
            "person": people.get(row["person_id"]),
            "inspection_run_id": inspections.get(row["person_id"]),
            "method_columns": _method_columns(row),
            "originals": [
                examples[identifier]
                for identifier in row["examples"]
                if identifier in examples
            ],
        }
        for row in ranked
    ]
    excluded.object_list = [
        row | {"person": people.get(row["person_id"])} for row in excluded
    ]
    sample_page = Paginator(run.inputs[: scope["sample_count"]], 10).get_page(
        query.get("sample_page")
    )
    sample_originals = [
        source
        for group in source_batches(
            case, scope, sample_page.object_list, with_content=False
        )
        for source in group
    ]
    used_ids = set(report["sample_source_ids"])
    sample_page.object_list = [
        {
            "original": source,
            "body": body,
            "contributed": row["id"] in used_ids,
            "exclusions": report.get("text_exclusions", {}).get(row["id"], []),
        }
        for source, (row, body) in zip(
            sample_originals,
            _originals(case, sample_page.object_list, saved=True),
            strict=True,
        )
    ]
    return report | {
        "ranked": ranked,
        "excluded": excluded,
        "nearest": people.get(nearest_id),
        "nearest_score": report["ranked"][0]["style_match"] if nearest_id else None,
        "combined_leaders": [people.get(key) for key in leader_ids],
        "originals_count": scope["sample_count"],
        "sample_page": sample_page,
        "pasted_text": scope["pasted_text"],
        "paste_exclusions": report.get("text_exclusions", {}).get("paste", []),
        "references_used": len(report["reference_source_ids"]),
        "ruled_out": [people.get(key) for key in scope["ruled_out_ids"]],
        "disputed_pair": [people.get(key) for key in direct],
        "disputed_conversation_count": len(conversations),
        "unidentified_group": ("unidentified group",) in disputed,
        "disputed_written_count": sum(
            context[0] not in {"direct", "group", "unidentified group"}
            for context in disputed
        ),
    }
