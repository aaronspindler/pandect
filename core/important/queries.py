"""Case marks visible in Important and at the evidence packet handoff."""

from django.db.models import Count, Q

from core.analysis.published import archived_result_ids
from core.evidence.queries import scoped_evidence
from core.evidence.types import KINDS
from core.models import ImportantItem


def visible_marks(case):
    active = Q(evidence_id__isnull=True)
    for kind in KINDS:
        active |= Q(
            evidence_kind=kind,
            evidence_id__in=scoped_evidence(case, kind)
            .filter(is_archived=False)
            .values("pk"),
        )
    return ImportantItem.objects.filter(
        active,
        case=case,
        marked_at__isnull=False,
    ).exclude(finding_result_id__in=archived_result_ids(case))


def packet_mark_counts(case):
    return visible_marks(case).aggregate(
        originals=Count("evidence_id"),
        findings=Count("finding_result_id"),
        replies=Count("chat_turn_id"),
    )
