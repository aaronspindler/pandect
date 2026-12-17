"""Case-scoped investigator text, including notes retained after removing a mark."""

from contextvars import ContextVar

from django.db.models import Q
from django.http import Http404
from django.urls import reverse

from cases.models import Case
from core.analysis.navigation import finding_url, run_url
from core.analysis.published import archived_result_ids, successful_results
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence.types import KINDS
from core.evidence_chat import corpus
from core.models import AnalysisReview, ImportantNote

_READING = ContextVar("search_note_path", default=())

TYPES = {"note": "Investigator note", "review": "Review reason", "case": "Case details"}


def rows(case, surface, through=None):
    if surface == "case":
        # Empty cases need no external index. Never send a generated case identifier.
        data = Case.objects.filter(pk=case.pk).exclude(description="")
        # The retained description belongs to the original case. A settings
        # save advances updated_at even when the description is unchanged.
        return data.filter(created_at__lte=through) if through else data
    results = successful_results(case).exclude(
        pk__in=archived_result_ids(case, through=through, include_imports=True)
    )
    if surface == "review":
        data = (
            AnalysisReview.objects.filter(case=case, result__in=results)
            .exclude(comment="")
            .select_related("result")
        )
    else:
        active = Q(item__finding_result__in=results) | Q(
            item__chat_turn__case=case,
            item__chat_turn__chat__case=case,
            item__chat_turn__status="complete",
        )
        for kind in KINDS:
            originals = active_at_cutoff(scoped_evidence(case, kind), kind, through)
            active |= Q(
                item__evidence_kind=kind, item__evidence_id__in=originals.values("pk")
            )
        data = ImportantNote.objects.filter(active, item__case=case).select_related(
            "item"
        )
    return data.filter(created_at__lte=through) if through else data


def read(
    case, surface, pk, start, size, *, through=None, filters=None, check_files=True
):
    if surface not in TYPES:
        return None
    filters = filters or {}
    if filters.get("record_type") and filters["record_type"] != surface:
        return None
    qs = rows(case, surface, through).filter(pk=pk)
    if after := filters.get("start"):
        qs = qs.filter(created_at__gte=after)
    if before := filters.get("end"):
        qs = qs.filter(created_at__lt=before)
    row = qs.first()
    if row is None:
        return None
    deps = []
    target = {}
    label = TYPES[surface]
    if surface == "note":
        from core.important.services import read_note_item
        from core.important.views import PER_PAGE

        # A reply can itself cite an earlier investigator note. Bound imported
        # chains and reject a cycle before attempting to resolve that reply.
        path = _READING.get()
        if row.pk in path or len(path) >= 32:
            return None
        token = _READING.set((*path, row.pk))
        try:
            item, _ = read_note_item(case, row.item_id, check_files=check_files)
        except Http404:
            return None
        finally:
            _READING.reset(token)
        if item.evidence_id:
            deps = [corpus.dependency(item.evidence_kind, item.evidence_id)]
        elif item.finding_result_id:
            target = {
                "result_id": str(item.finding_result_id),
                "item_index": item.item_index,
            }
        else:
            target = {"chat_turn_id": str(item.chat_turn_id)}
        newer = item.notes.filter(
            Q(created_at__gt=row.created_at)
            | Q(created_at=row.created_at, pk__gt=row.pk)
        ).count()
        url = reverse(
            "core:important:notes",
            args=[case.pk, row.item_id],
            query={"page": newer // PER_PAGE + 1},
            fragment=f"note-{pk}",
        )
        label = f"{label} · {row.created_at.date()}"
        text = row.body
    elif surface == "review":
        url = (
            finding_url(case.pk, row.result.run_id, row.item_index)
            if row.item_index is not None
            else run_url(case.pk, row.result.run_id)
        )
        target = {"result_id": str(row.result_id), "item_index": row.item_index}
        text = row.comment
        label = f"{label} · {row.get_decision_display()}"
    else:
        url = reverse(
            "core:analysis:index", args=[case.pk], fragment="case-description"
        )
        text = row.description
    found = corpus.make_material(
        surface,
        surface,
        None,
        row,
        deps,
        label,
        url,
        version=[str(row.pk), row.created_at.isoformat(), deps, target],
        suffix=text,
        start=start,
        size=size,
        value_ranges=[(0, len(text))],
    )
    found.locator.update(target)
    return found
