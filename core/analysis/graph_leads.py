"""Choose visible graph findings before pagination, grouping or citation counts."""

from django.db.models import Case, F, Q, When, Window
from django.db.models.functions import RowNumber

from core.analysis.catalogue import finding_queryset, raw_finding_item
from core.analysis.published import SUCCESSFUL
from core.analysis.report_suggestions_v1 import STATUS_OPERATIONS
from core.analysis.sources import cited_text_range
from core.models import AnalysisReview
from core.relationships import relationship_passage, reviewed_edges
from text.analysis.relationships import PREDICATES, QUALIFIERS

NARRATIVE = "narrative_relationships"


def visible_relationships(case, show_leads):
    edges = reviewed_edges(case).filter(
        result__run__case=case,
        result__run__operation=NARRATIVE,
        result__run__status__in=SUCCESSFUL,
    )
    eligible = Q(decision=AnalysisReview.Decision.ACCEPTED)
    if show_leads:
        eligible |= Q(decision__isnull=True) | Q(
            decision=AnalysisReview.Decision.UNRESOLVED
        )
    return edges.filter(eligible).annotate(saved_item=raw_finding_item())


def graph_findings(case, show_leads, *, history=False):
    filters = {"history": "all"} if history else {}
    rows = (
        finding_queryset(case, filters, case_wide_latest=True)
        .annotate(run_id=F("result__run_id"), raw_item=raw_finding_item())
        .only("id", "result_id", "item_index", "label")
    )
    # Exact replays have new projections, but the first relationship owns the
    # review. The full item includes both the source ID and the precise anchors.
    narrative = Q(result__run__operation=NARRATIVE)
    saved = visible_relationships(case, show_leads)
    leads = (
        rows.filter(narrative)
        .alias(
            position=Window(
                RowNumber(),
                partition_by="raw_item",
                order_by=[
                    F("result__run__created_at").desc(),
                    F("result__run_id").desc(),
                    "item_index",
                    "pk",
                ],
            )
        )
        .filter(position=1)
    )
    regular = ~narrative
    if not show_leads:
        # Match is_ai_suggestion() even in mixed deterministic/AI reports.
        suggestion = (
            Q(
                result__run__operation__in=STATUS_OPERATIONS,
                raw_item__values__has_key="status",
            )
            | Q(
                result__run__operation="question_synthesis",
                raw_item__values__has_key="section",
            )
            | Q(
                result__run__operation="claim_comparison",
                raw_item__values__Interpretation="AI suggestion",
            )
            | Q(result__run__operation="transcription", raw_item__text__gt="")
        )
        regular &= Case(When(suggestion, then=False), default=True)
    # Saved versions pin their own projection, even after an exact replay.
    if not history:
        narrative &= Q(pk__in=leads.values("pk"))
    return rows.filter(
        regular | (narrative & Q(raw_item__in=saved.values("saved_item")))
    )


def page_relationships(case, resolved, show_leads):
    selected = [
        finding
        for finding, run, sources, _ in resolved
        if run.operation == NARRATIVE and len(sources) == 1
    ]
    if not selected:
        return {}
    # Only the current batch of up to 48 saved items needs full citation checks.
    edges = visible_relationships(case, show_leads).filter(
        saved_item__in=[f.raw_item for f in selected]
    )
    return {
        f.pk: edge for edge in edges for f in selected if edge.saved_item == f.raw_item
    }


def valid_relationship(case, edge, item, source):
    span = cited_text_range(source, item, NARRATIVE)
    if not span or edge.evidence_id != source.item.pk:
        return False
    start, end = span
    if (
        not edge.quote.strip()
        or source.text[start:end] != edge.quote
        or item.get("text") != edge.quote
        or edge.predicate not in PREDICATES
        or edge.qualification not in QUALIFIERS
        or not all(
            name.strip() and name in edge.quote for name in (edge.subject, edge.object)
        )
        or item.get("values")
        != {
            "subject": edge.subject,
            "predicate": edge.predicate,
            "object": edge.object,
            "qualification": edge.qualification,
            "status": "candidate",
        }
    ):
        return False
    found, offset = relationship_passage(case, source, item, check_files=False)
    return bool(found and found.locator == edge.locator and offset == edge.start)
