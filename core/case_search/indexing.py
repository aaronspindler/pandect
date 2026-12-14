"""Case processing status and publication hooks for the Cloudflare search outbox."""

from datetime import timedelta
from itertools import batched

from django.db import transaction
from django.db.models import Count, Max, Q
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
from core.task_delivery import TaskDelivery, TaskStatus
from core.usage_budget import reserve_request

from . import r2
from .cloudflare import HostedSearchError, configured_destination
from .lifecycle import (
    case_setting_changed,
    changed,
    enqueue,
    exhausted_deletions,
    insert_sources,
    needs_wakeup,
    reset_delete_retries,
    retire,
    sync_index,
)
from .material import rows, source_coverage, surfaces
from .notices import NOTICES
from .policy import authorize

CLAIM_GRACE = timedelta(minutes=5)
INDEX_LABELS = {
    "disabled": "External services are off for this case or installation.",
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
        .filter(case_key=case.pk, retired=False)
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
    if removed and index.status == "failed":
        index.failures = 0
        enqueue(index)
    elif (removed or has_current) and needs_wakeup(index):
        enqueue(index)


def result_published(result):
    if result.run.operation in (
        "evidence_chat",
        "narrative_relationships",
        "qr_codes",
        "image_similarity",
    ):
        return
    index_id = (
        HostedSearchIndex.objects.filter(case_key=result.case_id, retired=False)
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
    if enabled:
        index = (
            HostedSearchIndex.objects.filter(
                case_key=case.pk, retired=False, revision=case.external_ai_revision
            )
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
        except AnalysisError:
            counts["coverage_incomplete"] = True
        else:
            sources_in_scope = coverage.total()
            counts["coverage"] = coverage
            counts["categories"] = categories
            counts["documents"] = coverage["indexed"] + coverage["partial"]
        if count_passages:
            # These are local passage receipts. Discovery may still add to them.
            items = HostedSearchItem.objects.filter(source__index=index)
            indexed = Q(status__in=("completed", "check"))
            counts.update(
                items.aggregate(
                    passages=Count("pk", filter=indexed),
                    awaiting_upload=Count(
                        "pk", filter=Q(status__in=("queued", "recover"))
                    ),
                    indexing=Count("pk", filter=Q(status="poll")),
                    rechecking=Count("pk", filter=Q(status="check")),
                    failed=Count(
                        "pk", filter=Q(status="error") | exhausted_deletions()
                    ),
                    pending_removal=Count("pk", filter=Q(status="delete")),
                    checked_at=Max("checked_at", filter=~Q(status="delete")),
                )
            )
            counts["preparing"] = status == "queued" and (
                index.phase < len(surfaces())
                or HostedSearchSource.objects.filter(index=index, dirty=True).exists()
                or HostedSearchRefresh.objects.filter(index=index).exists()
            )
    return {
        "status": status,
        "label": INDEX_LABELS[status],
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
    if not external_services_allowed(case):
        return False
    # Workers hold this lock throughout each step, including provider requests.
    index = (
        HostedSearchIndex.objects.select_for_update(skip_locked=True, of=("self",))
        .filter(
            Q(status="queued") | Q(recheck__page=0),
            case_key=case.pk,
            retired=False,
            revision=case.external_ai_revision,
            token=token,
        )
        .first()
    )
    if not index:
        return False
    authorize(case, index)
    if TaskDelivery.objects.filter(
        Q(status=TaskStatus.READY)
        | Q(
            status=TaskStatus.RUNNING,
            started_at__gte=timezone.now() - CLAIM_GRACE,
        ),
        task_path=sync_index.module_path,
        args_kwargs={"args": [str(index.pk), str(index.token)], "kwargs": {}},
    ).exists():
        return False
    # A lost delivery may have uploaded successfully before its receipt committed.
    HostedSearchItem.objects.filter(source__index=index, status="queued").update(
        status="recover"
    )
    enqueue(index)
    return True


@transaction.atomic
def recheck_case_search(case, actor, index_id):
    case = get_case(actor, case.pk, edit=True, lock=True)
    require_verified_email(actor)
    index = HostedSearchIndex.objects.filter(
        pk=index_id, case_key=case.pk, revision=case.external_ai_revision, retired=False
    ).first()
    if not external_services_allowed(case) or not index:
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
            revision=case.external_ai_revision,
            status="failed",
        )
        .first()
    )
    if not index or not external_services_allowed(case):
        return False
    authorize(case, index)
    if index.r2_bucket and index.r2_sync.get("batch"):
        from .recheck import restart

        checkpoint, _ = HostedSearchRecheck.objects.get_or_create(index=index)
        restart(index, checkpoint)
        enqueue(index)
        return True
    items = HostedSearchItem.objects.filter(source__index=index)
    errors = items.filter(status="error")
    errors.filter(remote_id="").update(status="recover", attempt_started_at=None)
    errors.update(status="queued", attempt_started_at=None)
    reset_delete_retries(items)
    from .recheck import restart_inventory

    # Retrying local receipts can reorder the provider inventory.
    checkpoint = getattr(index, "recheck", None)
    if checkpoint and checkpoint.page:
        restart_inventory(checkpoint)
    index.failures, index.error_code = 0, ""
    enqueue(index)
    return True


@transaction.atomic
def prepare_case_search(
    case, actor, *, retry=False, interrupted_token=None, use_r2=False
):
    case = get_case(actor, case.pk, edit=True, lock=True)
    require_verified_email(actor)
    if not external_services_allowed(case):
        return False
    destination = configured_destination()
    if destination is None:
        return False
    index = (
        HostedSearchIndex.objects.select_for_update()
        .filter(
            case_key=case.pk,
            retired=False,
            revision=case.external_ai_revision,
            **destination,
        )
        .first()
    )
    if not index:
        return not interrupted_token and case_setting_changed(case) is not None
    authorize(case, index)
    if use_r2:
        if case.owner_id != actor.pk:
            return False
        bucket = r2.configured_source(index.account)
        if not bucket or bucket == index.r2_bucket:
            return False
        retire(index, schedule_cleanup=True)
        replacement = HostedSearchIndex.objects.create(
            case_key=case.pk,
            revision=case.external_ai_revision,
            keyword_match_mode=index.keyword_match_mode,
            r2_bucket=bucket,
            **destination,
        )
        enqueue(replacement)
        return True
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
