"""Freeze and compare the original passages selected by a retained writer ranking."""

from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError
from core.analysis.source_selection import selection_uuid
from core.analysis.sources import output
from core.models import AnalysisResult, AnalysisRun
from text.analysis.attributed_sources import source_batches, verify_saved_membership
from text.analysis.full_writing_score import _originals
from text.analysis.full_writing_search import OPERATION, verify_full_membership
from text.analysis.pair_comparison import compare_documents
from text.analysis.pair_linguistics import prepare_document
from text.analysis.pair_methods import MAX_BUNDLE_DOCS, MAX_DOCUMENT_CHARS
from text.analysis.written_communication import reopen_written_reference

LINK_KEYS = {"ranking_run_id", "candidate_id"}


def _selected(ids, contributing):
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_BUNDLE_DOCS:
        raise ValidationError("This ranking has no inspectable pair of samples.")
    if len(set(ids)) != len(ids) or not set(ids).issubset(contributing):
        raise AnalysisError("source_changed")
    return ids


def _coverage(selected, eligible, contributing, total):
    if not len(selected) <= eligible <= contributing <= total:
        raise AnalysisError("source_changed")
    return {
        "selected": len(selected),
        "eligible": eligible,
        "contributing": contributing,
        "total": total,
    }


def freeze_ranked_pair(case, parameters, selections, previous_run, existing):
    """Use the two identifiers as a link; only the retained result chooses passages."""
    if previous_run:
        if (
            previous_run.operation != "pair_authorship"
            or previous_run.case_id != case.pk
            or previous_run.parameters != parameters
            or set(parameters) != {"writing_scope"}
        ):
            raise AnalysisError("source_changed")
        prior = parameters["writing_scope"]
        # Retry submissions carry the original evidence choices (including repeats
        # for separate attributed spans in the same evidence).
        retry_choices = [
            {"kind": row["kind"], "id": row["evidence_id"]}
            | ({"result_id": row["result_id"]} if row.get("result_id") else {})
            for row in previous_run.inputs
        ]
        if selections != retry_choices:
            raise ValidationError("Retry the saved writing selection.")
        parameters = {key: prior.get(key) for key in LINK_KEYS}
    elif selections or set(parameters) != LINK_KEYS:
        raise ValidationError("Choose a ranked person from a saved writing search.")

    run_id = selection_uuid(parameters["ranking_run_id"])
    person_id = selection_uuid(parameters["candidate_id"])
    if existing:
        receipt = existing.parameters.get("writing_scope", {})
        if (
            existing.operation != "pair_authorship"
            or existing.case_id != case.pk
            or receipt.get("ranking_run_id") != run_id
            or receipt.get("candidate_id") != person_id
        ):
            raise ValidationError("This submission was already used for another pair.")
        # An identical submission returns the existing run, even if a later
        # source change now prevents new processing. The reader rechecks access.
        return receipt, existing.inputs

    scope, inputs = _retained_selection(case, run_id, person_id)
    if previous_run and (scope != prior or inputs != previous_run.inputs):
        raise AnalysisError("source_changed")
    verify_full_membership(case, inputs)
    return scope, inputs


def _retained_selection(case, run_id, person_id):
    result = (
        AnalysisResult.objects.select_related("run")
        .filter(
            case=case,
            run__case=case,
            run_id=run_id,
            run__operation=OPERATION,
            run__status=AnalysisRun.Status.COMPLETE,
        )
        .first()
    )
    if result is None:
        raise ValidationError("Choose a completed writing search from this case.")
    parent = result.run.parameters["writing_scope"]
    report = result.data["full_writing_search"]
    for index, candidate in enumerate(report["ranked"]):
        if candidate["person_id"] == person_id and person_id in parent["candidates"]:
            position = index + 1
            break
    else:
        raise ValidationError("Choose a ranked person from this writing search.")

    paste = parent["pasted_text"]
    left = _selected(
        report.get("inspection_sample_ids"),
        {"paste"} if paste else report["sample_source_ids"],
    )
    right = _selected(candidate.get("inspection_ids"), report["reference_source_ids"])
    if len(paste) > MAX_DOCUMENT_CHARS or set(left).intersection(right):
        raise AnalysisError("source_changed")
    wanted = set(left + right)
    by_id = {row["id"]: row for row in result.run.inputs if row["id"] in wanted}
    if set(by_id) != wanted - {"paste"}:
        raise AnalysisError("source_changed")
    sample = [by_id[key] for key in left if key != "paste"]
    references = [by_id[key] for key in right]
    if any(row["writing_role"] != "sample" for row in sample) or any(
        row["writing_role"] != "reference" or row["writer"] != person_id
        for row in references
    ):
        raise AnalysisError("source_changed")

    # Keep the paste's declared origin for source verification only. Its text
    # was excluded from the ranking and must never enter either comparison side.
    origins = [row for row in result.run.inputs if row["writing_role"] == "origin"]
    inputs = sample + origins + references
    scope = {
        "version": 2,
        "ranking_run_id": run_id,
        "candidate_id": person_id,
        "ranking_position": position,
        "sample_count": len(sample),
        "pasted_text": paste,
        "coverage": {
            "left": _coverage(
                left,
                report["sample_inspection_eligible"],
                report["sample_used"],
                1 if paste else parent["sample_count"],
            ),
            "right": _coverage(
                right,
                candidate["inspection_eligible"],
                candidate["messages"],
                parent["candidates"][person_id],
            ),
        },
    }
    # Honor the original ranking's visibility rules, reusing the reader's
    # revision-keyed verification when someone has already viewed the report.
    verify_saved_membership(case, parent, result.run.inputs, result.pk)
    return scope, inputs


def analyze_ranked_pair(case, scope, inputs, progress):
    """Run the existing local pair methods on the exact source slices."""
    left = []
    right = []
    if scope["pasted_text"]:
        left.append(prepare_document("paste", scope["pasted_text"]))
    progress(10)
    scored_rows = (row for row in inputs if row["writing_role"] != "origin")
    for row, body in _originals(case, scored_rows):
        side = left if row["writing_role"] == "sample" else right
        side.append(prepare_document(row["id"], body))
    progress(35)
    result = compare_documents(left, right)
    if result["adequate"]:
        result["reason"] = (
            "No model has been validated for candidates selected by this case search."
        )
    progress(98)
    return output(
        "Pairwise authorship comparison",
        outcome="complete" if result["adequate"] else "insufficient",
    ) | {"pair_comparison": result}


def ranked_pair_sources(case, scope, inputs):
    """Return validated document slices and their original navigation coordinates."""
    sources = {}
    if scope["pasted_text"]:
        sources["paste"] = {
            "text": scope["pasted_text"],
            "title": "Saved pasted sample",
            "url": "",
            "offset": 0,
            "highlight": False,
        }
    scored = [row for row in inputs if row["writing_role"] != "origin"]
    native = [row for row in scored if row["kind"] == "text-message"]
    for batch in source_batches(case, {}, native):
        for source in batch:
            sources[source.id] = {
                "text": source.text,
                "title": source.item.title,
                "url": source.original_url,
                "offset": 0,
                "highlight": True,
            }
    for row in scored:
        if row["kind"] == "text-message":
            continue
        ref = reopen_written_reference(case, row, saved=True)
        sources[row["id"]] = {
            "text": ref.text,
            "title": ref.source.title,
            "url": ref.source.passage_url,
            "offset": ref.start,
            "highlight": ref.source.kind == "text",
        }
    return sources
