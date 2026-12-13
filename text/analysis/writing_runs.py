"""Select and analyze attributed writing, including retained search versions."""

from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError
from text.analysis.attributed_sources import (
    result_batches,
    snapshot_messages,
    writing_scope,
)
from text.analysis.contact_search import OPERATION as CONTACT_SEARCH
from text.analysis.contact_search import freeze_contact_request
from text.analysis.full_writing_search import OPERATION as FULL_WRITING_SEARCH
from text.analysis.full_writing_search import freeze_full_writing_request

WRITING_SEARCHES = {CONTACT_SEARCH, FULL_WRITING_SEARCH}


def uses_writing_inventory(operation, parameters):
    """Ranked pairs refer to the full retained search, unlike explicit pairs."""
    return operation in WRITING_SEARCHES or (
        operation == "pair_authorship"
        and isinstance(parameters, dict)
        and ("ranking_run_id" in parameters or "writing_scope" in parameters)
    )


def freeze_writing_request(case, operation, parameters, selections, previous, existing):
    """Return the exact settings and originals, or defer to ordinary selection."""
    if uses_writing_inventory(operation, parameters):
        if operation == CONTACT_SEARCH:
            freeze = freeze_contact_request
        elif operation == FULL_WRITING_SEARCH:
            freeze = freeze_full_writing_request
        else:
            from text.analysis.ranked_pair import freeze_ranked_pair

            freeze = freeze_ranked_pair
        scope, snapshots = freeze(case, parameters, selections, previous, existing)
        return {"writing_scope": scope}, snapshots
    scope = writing_scope(operation, parameters)
    if not scope:
        return None
    if ("period_split" in scope) != (operation == "style_change"):
        raise ValidationError("Choose the required message periods.")
    return parameters, snapshot_messages(case, scope, selections)


def analyze_writing(run, case, writing, operation, report_progress):
    if not writing:
        raise AnalysisError("source_changed")
    source_lengths = None
    if run.operation in WRITING_SEARCHES:
        data = operation.function(case, writing, run.inputs, report_progress)
    elif run.operation == "pair_authorship":
        from text.analysis.ranked_pair import analyze_ranked_pair

        data = analyze_ranked_pair(case, writing, run.inputs, report_progress)
    else:
        from text.analysis.attributed_writing import analyze_attributed_writing

        data = analyze_attributed_writing(case, run, writing, report_progress)
        source_lengths = {
            source.id: len(source.text)
            for batch in result_batches(
                case, writing, run.inputs, data, with_content=True
            )
            for source in batch
        }
    return data, source_lengths
