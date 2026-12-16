"""Base queries for same-case published analysis and exact result history."""

from django.db.models import OuterRef, Q, Subquery, UUIDField, Value
from django.db.models.expressions import RawSQL

from core.evidence.queries import inactive_at_cutoff, scoped_evidence
from core.evidence.types import KINDS
from core.models import AnalysisResult, ExtractedPassage

SUCCESSFUL = ("complete", "partial", "empty")
PASSAGE_OPERATIONS = ("native_text", "ocr", "plate_ocr", "transcription")
EARLIER_IDENTIFIER_VERSIONS = ("1", "2", "3")
IDENTIFIER_WARNINGS = {
    "Phone candidate": "Earlier rules could mistake coordinates for phone numbers.",
    "URL": "Earlier rules could remove a closing character from a URL.",
    "Domain candidate": "Earlier rules could count a domain inside a URL separately.",
}
EARLIER_IDENTIFIER_CANDIDATES = Q(
    result__run__operation="entities",
    result__run__method_version__in=EARLIER_IDENTIFIER_VERSIONS,
    label__in=tuple(IDENTIFIER_WARNINGS),
)


def earlier_identifier_rules(run):
    return (
        run.operation == "entities"
        and run.method_version in EARLIER_IDENTIFIER_VERSIONS
    )


def archived_result_ids(case, *, through=None, include_imports=False):
    """Search also excludes imported rows whose source export is unavailable."""
    unavailable = Q(is_archived=True)
    if through:
        unavailable |= Q(archive_changed_at__gt=through) | Q(created_at__gt=through)
    return result_ids_for_sources(
        case,
        {
            kind: scoped_evidence(case, kind).filter(
                inactive_at_cutoff(kind, through) if include_imports else unavailable
            )
            for kind in KINDS
        },
    )


def result_ids_for_sources(case, originals):
    """Find results by typed source, including report-only inputs."""
    sources = [
        rows.order_by()
        .annotate(source_kind=Value(kind))
        .values_list("source_kind", "pk")
        for kind, rows in originals.items()
    ]
    selected = sources[0].union(*sources[1:], all=True).order_by()
    sql, params = selected.query.sql_with_params()
    return RawSQL(
        f"""
        WITH selected(kind, evidence_id) AS ({sql})
        SELECT result.id
          FROM selected
          JOIN core_analysisrun run
            ON run.case_id = %s
           AND run.inputs @> jsonb_build_array(jsonb_build_object(
               'kind', selected.kind, 'evidence_id', selected.evidence_id::text
           ))
          JOIN core_analysisresult result ON result.run_id = run.id
         WHERE result.case_id = %s
        UNION
        SELECT finding.result_id
          FROM selected
          JOIN core_analysisfindingsource source
            ON source.case_id = %s
           AND source.kind = selected.kind AND source.evidence_id = selected.evidence_id
          JOIN core_analysisfinding finding ON finding.id = source.finding_id
         WHERE finding.case_id = %s
        """,
        (*params, case.pk, case.pk, case.pk, case.pk),
        output_field=UUIDField(),
    )


def successful_results(case):
    return AnalysisResult.objects.filter(
        case=case, run__case=case, run__status__in=SUCCESSFUL
    ).filter(Q(run__previous_run__isnull=True) | Q(run__previous_run__case=case))


def latest_successful_run_id(case, outer_equivalence_field):
    """Select the latest equivalent published run before applying display filters."""
    runs = (
        successful_results(case)
        .filter(run__equivalence_key=OuterRef(outer_equivalence_field))
        .order_by("-run__created_at", "-run_id")
    )
    return Subquery(runs.values("run_id")[:1])


def latest_successful_run_ids(case):
    """Select the current runs together for an unfiltered case catalogue."""
    return (
        successful_results(case)
        .order_by("run__equivalence_key", "-run__created_at", "-run_id")
        .distinct("run__equivalence_key")
        .values("run_id")
    )


def published_passages(case):
    return ExtractedPassage.objects.filter(
        case=case,
        result__case=case,
        result__run__case=case,
        result__run__status__in=("complete", "partial"),
    )
