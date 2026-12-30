"""Case processing status and publication hooks for the Cloudflare search outbox."""

from datetime import timedelta
from itertools import batched

from django.db import transaction
from django.db.models import Count, Exists, Max, Min, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from cases.external import external_services_allowed
from cases.permissions import get_case, require_verified_email
from core.analysis.errors import AnalysisError
from core.evidence_chat.search_budget import timed_query
from core.models import (
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRecheck,
    HostedSearchRefresh,
    HostedSearchSource,
)
from core.usage_budget import reserve_request

from . import material
from .cloudflare import HostedSearchError, configured_destination, inventory_capacity
from .lifecycle import (
    case_setting_changed,
    changed,
    enqueue,
    exhausted_deletions,
    insert_sources,
    invalidate_reply_notes,
    needs_wakeup,
    reset_delete_retries,
    resume_interrupted,
    retire,
    sync_index,
)
from .material import rows, source_coverage, surfaces
from .notices import NOTICES
from .policy import authorize

INDEX_LABELS = {
    "disabled": "External services are off for this case or installation.",
    "disabled_after_delete": "Private search is off after a deletion request.",
    "unprepared": "The private search instance is awaiting preparation.",
    "queued": "Cloudflare search indexing is in progress.",
    "ready": "Search indexing finished.",
    "failed": "Cloudflare search indexing needs attention.",
}


def add_sources(case_id, source, ids):
    # Bulk message imports bypass post_save.
    changed(case_id, "original", "text-message" if source == "message" else source, ids)


def evidence_archive_changed(case, actor, kind, item_id, *, archived):
    from .archive import refresh_evidence

    refresh_evidence(case, kind, item_id, archived=archived)


@transaction.atomic
def refresh_vehicle_trips(case, vehicle_ids):
    """Reconcile searchable trips after their current generations change."""
    from geo.trip_models import VehicleTrip

    index = (
        HostedSearchIndex.objects.select_for_update()
        .filter(case_key=case.pk, retired=False, r2_bucket="")
        .first()
    )
    if not index:
        return

    current = (
        rows(case, "trip", "possible-trip")
        .filter(vehicle_id__in=vehicle_ids)
        .order_by()
        .values_list("pk", flat=True)
    )
    obsolete = (
        VehicleTrip.objects.filter(case=case, vehicle_id__in=vehicle_ids)
        .exclude(pk__in=current)
        .values("pk")
    )
    removed = (
        HostedSearchItem.objects.filter(
            source__index=index,
            source__surface="trip",
            source__kind="possible-trip",
            source__source_key__in=obsolete,
        )
        .exclude(status="delete")
        .update(status="delete")
    )
    has_current = False
    for chunk in batched(current.iterator(chunk_size=500), 500, strict=False):
        has_current = True
        insert_sources(index, "trip", "possible-trip", chunk, refresh=False)
    notes = invalidate_reply_notes(index)
    if removed and index.status == "failed":
        index.failures = 0
        enqueue(index)
    elif (removed or has_current or notes) and needs_wakeup(index):
        enqueue(index)


def result_published(result):
    if result.run.operation in (
        "evidence_chat",
        "qr_codes",
        "image_similarity",
        "email_references",
        "exhibit_inventory",
        "email_attachments",
        "travel_history",
        "bagit_receipt",
        "droid_report",
        "event_notices",
    ):
        return
    if result.run.operation == "source_dependence" and result.run.method_version == "2":
        return
    index_id = (
        HostedSearchIndex.objects.filter(
            case_key=result.case_id, retired=False, r2_bucket=""
        )
        .values_list("pk", flat=True)
        .first()
    )
    if index_id is None:
        return
    from core.analysis.published import latest_successful_run_id
    from core.models import AnalysisResult

    # A newer successful result can supersede an older version of this analysis.
    obsolete_results = AnalysisResult.objects.filter(
        case_id=result.case_id,
        run__case_id=result.case_id,
        run__equivalence_key=result.run.equivalence_key,
    ).exclude(run_id=latest_successful_run_id(result.case, "run__equivalence_key"))
    changed(result.case_id, "report", "", [result.pk])
    current_findings = (
        rows(result.case, "finding", "")
        .filter(result=result)
        .order_by()
        .values_list("pk", flat=True)
    )
    obsolete_findings = (
        HostedSearchSource.objects.filter(
            index_id=index_id,
            surface="finding",
            kind="",
            hostedsearchitem__isnull=False,
            source_key__in=obsolete_results.filter(
                findings__case_id=result.case_id
            ).values("findings__pk"),
        )
        .order_by()
        .values_list("source_key", flat=True)
    )
    # Earlier extractions remain retained and independently searchable.
    passages = (
        rows(result.case, "passage", "")
        .filter(result=result)
        .order_by()
        .values_list("pk", flat=True)
    )
    for surface, ids in (
        ("finding", current_findings.union(obsolete_findings)),
        ("passage", passages),
    ):
        for chunk in batched(ids.iterator(chunk_size=500), 500, strict=False):
            changed(result.case_id, surface, "", chunk)


def search_index_state(case):
    """Read the current index and recheck state without scanning passages."""
    index = None
    enabled = external_services_allowed(case)
    if case.search_index_deleted:
        return None, "disabled_after_delete", ""
    if enabled:
        index = (
            HostedSearchIndex.objects.filter(
                case_key=case.pk,
                retired=False,
                r2_bucket="",
                revision=case.external_ai_revision,
            )
            .exclude(status="paused")
            .select_related("recheck")
            .first()
        )
    recheck = getattr(index, "recheck", None)
    status = "disabled" if not enabled else (index.status if index else "unprepared")
    code = index.error_code if index else ""
    if (
        recheck
        and recheck.page == 0
        and not (status == "failed" and index.failures and code)
    ):
        status, code = "queued", ""
    return index, status, code


def indexed_sources(index):
    """Count each clean member only after every current leader window is usable."""
    sources = HostedSearchSource.objects.filter(index=index, dirty=False)
    windows = HostedSearchItem.objects.filter(source_id=OuterRef("pk")).exclude(
        status="delete"
    )
    complete = sources.filter(
        Exists(windows),
        ~Exists(windows.exclude(status__in=("completed", "check"))),
        group_leader__isnull=True,
    )
    return (
        sources.alias(leader=Coalesce("group_leader_id", "pk"))
        .filter(leader__in=complete.values("pk"))
        .count()
    )


def _processing_coverage_issue(case, index, actor_id):
    try:
        authorize(case, index)
    except HostedSearchError:
        return "configuration"
    if not reserve_request(
        "processing-coverage",
        actor_id,
        case.pk,
        installation_limit=36,
        account_limit=16,
        case_limit=24,
        window=timedelta(minutes=1),
    ):
        return "limit"
    return ""


def search_index_status(case, *, count_passages=True, processing_actor_id=None):
    index, status, code = search_index_state(case)
    recheck = getattr(index, "recheck", None)
    if code == "search_unavailable":
        reason = "The last Cloudflare indexing request did not complete."
    elif code == "search_item_failed":
        reason = "Cloudflare could not index some passages."
    else:
        reason = NOTICES.get(
            code, "Cloudflare search indexing was interrupted." if code else ""
        )
    counts = {"documents": 0, "passages": 0}
    sources_in_scope = None
    issue = (
        _processing_coverage_issue(case, index, processing_actor_id)
        if index and processing_actor_id is not None
        else ""
    )
    if issue:
        counts = {"coverage_incomplete": True, "coverage_issue": issue}
    elif index:
        try:
            with timed_query(seconds=1, error_code="search_coverage_timeout"):
                coverage, categories = source_coverage(case, index)
                if count_passages:
                    counts.update(material.extraction_coverage(case))
        except AnalysisError:
            counts["coverage_incomplete"] = True
        else:
            sources_in_scope = coverage.total()
            counts["coverage"] = coverage
            counts["categories"] = categories
            counts["documents"] = coverage["indexed"]
            counts["with_passages"] = coverage["indexed"] + coverage["partial"]
        if count_passages:
            # These are local passage receipts. Discovery may still add to them.
            items = HostedSearchItem.objects.filter(source__index=index)
            indexed = Q(status__in=("completed", "check"))
            counts.update(
                items.aggregate(
                    desired=Count("pk", filter=~Q(status="delete")),
                    passages=Count("pk", filter=indexed),
                    awaiting_upload=Count(
                        "pk", filter=Q(status__in=("queued", "recover", "repair"))
                    ),
                    indexing=Count("pk", filter=Q(status="poll")),
                    rechecking=Count("pk", filter=Q(status="check")),
                    failed=Count(
                        "pk", filter=Q(status="error") | exhausted_deletions()
                    ),
                    pending_removal=Count("pk", filter=Q(status="delete")),
                    checked_at=Max("checked_at", filter=~Q(status="delete")),
                    oldest_pending_at=Min(
                        "available_at",
                        filter=Q(status__in=("queued", "recover", "repair", "poll")),
                    ),
                )
            )
            counts["verification_excess"] = max(
                0, counts["desired"] - inventory_capacity()
            )
            counts["progressed_at"] = index.progressed_at
            last_progress = max(
                (
                    stamp
                    for stamp in (index.progressed_at, counts["oldest_pending_at"])
                    if stamp
                ),
                default=None,
            )
            counts["stalled"] = bool(
                counts["oldest_pending_at"]
                and last_progress < timezone.now() - timedelta(hours=1)
            )
            counts["preparing"] = status == "queued" and (
                index.phase < len(surfaces())
                or HostedSearchSource.objects.filter(index=index, dirty=True).exists()
                or HostedSearchRefresh.objects.filter(index=index).exists()
            )
    return {
        "status": status,
        "label": (
            "No eligible text for semantic search yet."
            if status == "ready" and not index.provisioned
            else INDEX_LABELS[status]
        ),
        "reason": reason,
        "provisioned": bool(index and index.provisioned),
        "sources_in_scope": sources_in_scope,
        "index_id": index.pk if index else None,
        "recheck_page": recheck.page if recheck else None,
        "rechecked_at": recheck.rechecked_at if recheck else None,
        **counts,
        "can_retry": status == "failed",
        "token": index.token if index else None,
    }


@transaction.atomic
def nudge_case_search(case, actor, token):
    case = get_case(actor, case.pk, edit=True, lock=True)
    require_verified_email(actor)
    if case.search_index_deleted or not external_services_allowed(case):
        return False
    # Workers hold this lock throughout each step, including provider requests.
    index = (
        HostedSearchIndex.objects.select_for_update(skip_locked=True, of=("self",))
        .filter(
            Q(status="queued") | Q(recheck__page=0),
            case_key=case.pk,
            retired=False,
            r2_bucket="",
            revision=case.external_ai_revision,
            token=token,
        )
        .first()
    )
    if not index:
        return False
    authorize(case, index)
    return resume_interrupted(index)


@transaction.atomic
def recheck_case_search(case, actor, index_id):
    case = get_case(actor, case.pk, edit=True, lock=True)
    require_verified_email(actor)
    index = HostedSearchIndex.objects.filter(
        pk=index_id,
        case_key=case.pk,
        revision=case.external_ai_revision,
        retired=False,
        r2_bucket="",
    ).first()
    if case.search_index_deleted or not external_services_allowed(case) or not index:
        return False
    authorize(case, index)
    _, created = HostedSearchRecheck.objects.get_or_create(index=index)
    if not created and not HostedSearchRecheck.objects.filter(
        index=index, page__isnull=True
    ).update(page=0):
        return False
    # A worker holding the index lock will either consume this token or publish
    # its successor. Both read the durable request before doing further work.
    sync_index.enqueue(str(index.pk), str(index.token))
    return True


@transaction.atomic
def resume_case_search(case, actor):
    """Retry failed receipts and continue discovery from its saved position."""
    case = get_case(actor, case.pk, edit=True, lock=True)
    require_verified_email(actor)
    index = (
        HostedSearchIndex.objects.select_for_update()
        .filter(
            case_key=case.pk,
            retired=False,
            r2_bucket="",
            revision=case.external_ai_revision,
            status="failed",
        )
        .first()
    )
    if case.search_index_deleted or not index or not external_services_allowed(case):
        return False
    authorize(case, index)
    items = HostedSearchItem.objects.filter(source__index=index)
    from .recheck import reset_failures, restart_inventory

    repairs = reset_failures(items)
    reset_delete_retries(items)
    # Known remote errors need a verified removal before reusing their keys.
    # Retrying local receipts can also reorder the provider inventory.
    checkpoint = getattr(index, "recheck", None)
    if repairs and not checkpoint:
        checkpoint, _ = HostedSearchRecheck.objects.get_or_create(index=index)
    if checkpoint and (repairs or checkpoint.page):
        restart_inventory(checkpoint)
    index.failures, index.error_code = 0, ""
    enqueue(index)
    return True


@transaction.atomic
def prepare_case_search(case, actor, *, retry=False, interrupted_token=None):
    case = get_case(actor, case.pk, edit=True, lock=True)
    require_verified_email(actor)
    if case.search_index_deleted or not external_services_allowed(case):
        return False
    destination = configured_destination()
    if destination is None:
        return False
    index = (
        HostedSearchIndex.objects.select_for_update()
        .filter(
            case_key=case.pk,
            retired=False,
            r2_bucket="",
            revision=case.external_ai_revision,
            **destination,
        )
        .first()
    )
    if (
        not index
        or index.status == "paused"
        or index.error_code in ("search_disabled", "search_configuration")
    ):
        return not interrupted_token and case_setting_changed(case) is not None
    authorize(case, index)
    if interrupted_token is not None and (
        index.token != interrupted_token or index.status != "queued"
    ):
        return False
    if index.status == "queued" and not interrupted_token:
        return False
    if retry or interrupted_token or index.status == "ready":
        from .recheck import restart

        checkpoint, _ = HostedSearchRecheck.objects.get_or_create(index=index)
        restart(index, checkpoint)
        enqueue(index)
        return True
    return False


@transaction.atomic
def delete_case_search(case, actor, *, index_id, revision):
    """Fence this instance and suppress automatic rebuild until a fresh opt-in."""
    case = get_case(actor, case.pk, owner=True, lock=True)
    require_verified_email(actor)
    if case.external_ai_revision != revision or case.search_index_deleted:
        return False
    index = (
        HostedSearchIndex.objects.select_for_update()
        .filter(pk=index_id, case_key=case.pk, retired=False, r2_bucket="")
        .first()
    )
    if not index:
        return False
    case.search_index_deleted = True
    case.save(update_fields=["search_index_deleted"])
    destination = configured_destination()
    retire(
        index,
        schedule_cleanup=bool(
            external_services_allowed(case)
            and destination
            and destination["account"] == index.account
        ),
    )
    return True
