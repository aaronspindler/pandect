"""Base queries for same-case published analysis and exact result history."""

from django.db.models import OuterRef, Q, Subquery, UUIDField, Value
from django.db.models.expressions import RawSQL

from core.evidence.queries import inactive_at_cutoff, scoped_evidence
from core.evidence.types import KINDS
from core.models import AnalysisFinding, AnalysisResult, ExtractedPassage
from image.analysis import PLATE_LINE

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
# Older projections already have match keys. The bounded preview contains the
# original line, and the v3 projection recorded the model's partial flag here.
# Check both before grouping, without rewriting historical results or passages.
UNQUALIFIED_PLATES = Q(result__run__operation="plate_ocr") & (
    Q(weak=True)
    | ~Q(preview__regex=PLATE_LINE)
    | Q(search_text__contains="\nIncomplete recognition: True")
)


def earlier_plate_warning(run):
    if run.operation == "plate_ocr" and run.method_version in ("1", "2", "3"):
        return (
            "Earlier plate checks could index partial or ambiguous readings. "
            "Check the original before using this text."
        )
    return ""


def earlier_identifier_rules(run):
    return (
        run.operation == "entities"
        and run.method_version in EARLIER_IDENTIFIER_VERSIONS
    )


def unqualified_identifiers(case):
    """Exclude ineligible plate readings and identifiers citing those readings."""
    plates = AnalysisFinding.objects.filter(
        case=case,
        result__case=case,
        result__run__case=case,
        result__run__operation="plate_ocr",
    ).values("result_id", "item_index", "preview", excluded=UNQUALIFIED_PLATES)
    sql, params = plates.query.sql_with_params()
    # Materialize both lookups to avoid comparing all findings before checking
    # the plate operation or expanding the same result for every finding.
    # The retained source selects image projections. Only an exact citation of
    # an eligible reading can support the projected text at the same index.
    # A plate line fits in 23 characters, so guard the range cast accordingly.
    derived = RawSQL(
        f"""
        WITH plate AS MATERIALIZED (
            SELECT result_id, jsonb_object_agg(item_index, preview)
                              FILTER (WHERE NOT excluded) AS readings
              FROM ({sql}) candidate
             GROUP BY result_id
            HAVING bool_or(excluded)
        ),
        extraction AS MATERIALIZED (
            SELECT result.id AS result_id, source->>'id' AS source_id, ARRAY(
                SELECT CASE WHEN item->'source_ids' = jsonb_build_array(source->>'id')
                     AND anchor->>'source_id' = source->>'id'
                     AND item->'anchors'->1 IS NULL
                     AND anchor->>'derived_result_id' = plate.result_id::text
                     AND anchor->'extraction_ranges'->1 IS NULL
                     AND jsonb_typeof(part->'finding_index') = 'number'
                     AND part->'end' = to_jsonb(first_char + length(item->>'text'))
                     AND substr(plate.readings->>(part->>'finding_index'),
                                first_char + 1, length(item->>'text')) = item->>'text'
                     THEN item->>'text' END
                  FROM jsonb_array_elements(
                       CASE WHEN jsonb_typeof(result.data->'items') = 'array'
                            THEN result.data->'items' END
                  ) WITH ORDINALITY AS occurrence(item, n)
                 CROSS JOIN LATERAL (
                    SELECT item->'anchors'->0 AS anchor,
                           item->'anchors'->0->'extraction_ranges'->0 AS part
                 ) citation
                 CROSS JOIN LATERAL (
                    SELECT CASE WHEN (part->'start')::text ~ '^[0-9]{{1,2}}$'
                                THEN (part->'start')::int END AS first_char
                 ) position
                 ORDER BY n
            ) AS supported
              FROM plate
              JOIN core_analysisrun run
                ON run.case_id = %s AND run.operation = 'entities'
               AND run.inputs @> jsonb_build_array(jsonb_build_object(
                   'kind', 'image', 'result_id', plate.result_id::text
               ))
              JOIN LATERAL jsonb_array_elements(
                   CASE WHEN jsonb_typeof(run.inputs) = 'array' THEN run.inputs END
              ) source ON source->>'result_id' = plate.result_id::text
              JOIN core_analysisresult result
                ON result.run_id = run.id AND result.case_id = %s
        )
        SELECT saved.finding_id
          FROM extraction
          JOIN core_analysisfindingsource saved
            ON saved.case_id = %s AND saved.kind = 'image'
           AND saved.source_id::text = extraction.source_id
          JOIN core_analysisfinding finding
            ON finding.id = saved.finding_id AND finding.case_id = saved.case_id
           AND finding.result_id = extraction.result_id
         WHERE extraction.supported[finding.item_index + 1]
               IS DISTINCT FROM finding.preview
        """,
        (*params, case.pk, case.pk, case.pk),
        output_field=UUIDField(),
    )
    return UNQUALIFIED_PLATES | Q(pk__in=derived)


def archived_result_ids(
    case, *, through=None, include_imports=False, archived_inputs=None
):
    """Find results that use archived originals, including report-only inputs."""
    if archived_inputs is None:
        unavailable = Q(is_archived=True)
        if through:
            unavailable |= Q(archive_changed_at__gt=through) | Q(created_at__gt=through)
        archived_inputs = {
            kind: inactive_at_cutoff(kind, through) if include_imports else unavailable
            for kind in KINDS
        }
    sources = [
        scoped_evidence(case, kind)
        .filter(archived)
        .order_by()
        .annotate(archive_kind=Value(kind))
        .values_list("archive_kind", "pk")
        for kind, archived in archived_inputs.items()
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
