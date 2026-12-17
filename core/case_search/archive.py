"""Refresh search material linked to an archive or restore transition."""

from dataclasses import dataclass
from uuid import UUID

from django.db import IntegrityError, connection, transaction
from django.db.models import CharField, F, Q, Subquery
from django.db.models.expressions import RawSQL
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast
from django.utils import timezone

from core.analysis.errors import AnalysisError
from core.analysis.published import archived_result_ids
from core.evidence.queries import IMPORT_DOCUMENT, scoped_evidence
from core.evidence.types import CALL_KINDS
from core.evidence_chat.search_budget import timed_query
from core.models import (
    AnalysisFinding,
    AnalysisFindingSource,
    AnalysisResult,
    ExtractedPassage,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRefresh,
    HostedSearchRefreshResult,
    HostedSearchSource,
)
from geo.models import VehicleTrip
from phone.models import CallEvidenceAttachment, ConversationSessionMember

from . import cloudflare, conversations, material
from .lifecycle import (
    due_deletions,
    enqueue,
    insert_sources,
    needs_wakeup,
    sources_with_receipts,
)
from .policy import active_case

REFRESH_LIMIT = 128


@dataclass(frozen=True)
class RefreshPage:
    refresh: HostedSearchRefresh
    surface: str = ""
    kind: str = ""
    archived: bool = False
    ids: tuple[UUID, ...] = ()


def _linked_inputs(case, kind, item_id):
    imports = {}
    # A different screenshot region can supply the same text after an archive.
    # Let the canonical reader decide which region is current at delivery.
    linked = Q(
        screenshot_context__case=case,
        screenshot_context__time_source_kind=kind,
        screenshot_context__time_source_id=item_id,
    )
    if kind == "image":
        linked |= Q(
            screenshot_sources__case=case,
            screenshot_sources__image_id=item_id,
            screenshot_sources__source_sha256=F("screenshot_sources__image__sha256"),
        )
    elif kind == "document":
        # Include all children on both sides of an archive transition, even
        # when a stored source hash no longer matches the document.
        imports = {
            child: Q(**{path + "_id": item_id})
            for child, path in IMPORT_DOCUMENT.items()
        }
        linked |= imports["text-message"]
        for clock_kind, imported in imports.items():
            linked |= Q(pk__in=material.messages_timed_by(case, clock_kind, imported))
    return imports | {"text-message": linked}


def _affected_results(case, kind, item_id, trips):
    """Resolve saved-run dependencies within PostgreSQL, without loading the graph."""
    direct = Q(run__inputs__contains=[{"kind": kind, "evidence_id": str(item_id)}])
    linked = _linked_inputs(case, kind, item_id)
    # Include both the input manifest and links kept only on legacy findings
    # before following references to results copied by later runs.
    if kind in IMPORT_DOCUMENT:
        linked[kind] = linked.get(kind, Q()) | Q(pk=item_id)
    direct |= Q(pk__in=archived_result_ids(case, archived_inputs=linked))
    results = AnalysisResult.objects.filter(case=case, run__case=case)
    sessions = ConversationSessionMember.objects.filter(
        case=case, session__case=case, message__case=case
    )
    if kind == "document":
        sessions = sessions.filter(
            message__communication_context__source_document_id=item_id
        )
    elif kind == "text-message":
        sessions = sessions.filter(message_id=item_id)
    if kind in {"document", "text-message"}:
        results = results.alias(
            saved_session_key=KeyTextTransform(
                "session", KeyTransform("_saved_session_range", F("run__parameters"))
            )
        )
        direct |= Q(
            saved_session_key__in=Subquery(
                sessions.order_by()
                .annotate(session_key=Cast("session_id", CharField()))
                .values("session_key"),
                output_field=CharField(),
            )
        )
    if kind in {"document", "vehicle-location"}:
        trip_sql, trip_params = (
            trips.order_by().values("generation_id").distinct().query.sql_with_params()
        )
        direct |= Q(
            run_id__in=RawSQL(
                f"""
                SELECT r.id
                  FROM core_analysisrun r
                  JOIN ({trip_sql}) AS trip ON r.parameters @> jsonb_build_object(
                      'groups', jsonb_build_array(jsonb_build_object(
                          'origin', 'trip', 'generation_id', trip.generation_id::text
                      )))
                 WHERE r.case_id = %s AND r.operation = 'journey_claims'
                """,
                (*trip_params, case.pk),
            )
        )
    seed_sql, seed_params = (
        results.filter(direct).order_by().values("pk").query.sql_with_params()
    )
    return results.filter(
        pk__in=RawSQL(
            f"""
            WITH RECURSIVE affected(id) AS (
                {seed_sql}
                UNION
                SELECT later_result.id
                  FROM affected old
                  JOIN core_analysisrun later ON later.case_id = %s AND (
                      later.inputs @> jsonb_build_array(jsonb_build_object(
                          'result_id', old.id::text
                      )) OR later.parameters @> jsonb_build_object(
                          'finding_refs', jsonb_build_array(jsonb_build_object(
                              'result_id', old.id::text
                          ))
                      )
                  )
                  JOIN core_analysisresult later_result
                    ON later_result.run_id = later.id
                       AND later_result.case_id = later.case_id
            )
            SELECT id FROM affected
            """,
            (*seed_params, case.pk),
        )
    )


def _prepare_analysis(case, refresh, trips):
    # Keep graph discovery out of the index transaction. Persist its output
    # once so report, finding, and passage pages can share the same result IDs.
    current = HostedSearchRefresh.objects.filter(pk=refresh.pk, superseded=False)
    try:
        with timed_query(seconds=10, error_code="search_refresh_timeout"):
            if not current.filter(analysis_prepared=False).exists():
                return
            affected = _affected_results(case, refresh.kind, refresh.source_key, trips)
            sql, params = affected.order_by().values("pk").query.sql_with_params()
            table = connection.ops.quote_name(HostedSearchRefreshResult._meta.db_table)
            with connection.cursor() as cursor:
                # JIT compilation can take seconds even for one affected result.
                # On failure timed_query rolls back the local setting too.
                cursor.execute("SHOW jit")
                jit_enabled = cursor.fetchone()[0] == "on"
                if jit_enabled:
                    cursor.execute("SET LOCAL jit = off")
                cursor.execute(
                    f"""
                    INSERT INTO {table} (id, refresh_id, result_id)
                    SELECT gen_random_uuid(), %s, result_id
                    FROM ({sql}) AS affected(result_id)
                    ON CONFLICT (refresh_id, result_id) DO NOTHING
                    """,
                    (refresh.pk, *params),
                )
                if jit_enabled:
                    cursor.execute("SET LOCAL jit = on")
            current.update(analysis_prepared=True)
    except AnalysisError as error:
        raise cloudflare.HostedSearchError(error.code) from None
    except IntegrityError:
        if current.exists():
            raise


def _affected_analysis(case, refresh, trips, children):
    if not refresh.analysis_prepared:
        _prepare_analysis(case, refresh, trips)
    kind, item_id = refresh.kind, refresh.source_key
    results = AnalysisResult.objects.filter(
        case=case,
        run__case=case,
        pk__in=refresh.analysis_results.values("result_id"),
    )
    # Old projections can still record an original link separately from the
    # run's manifest. An archived link withdraws findings and passages from that result.
    finding_results = AnalysisFindingSource.objects.filter(
        case=case, finding__case=case, kind=kind, evidence_id=item_id
    ).values("finding__result_id")
    findings = AnalysisFinding.objects.filter(
        Q(result__in=results) | Q(result_id__in=finding_results),
        case=case,
        result__case=case,
        result__run__case=case,
    )
    passages = ExtractedPassage.objects.filter(
        Q(result__in=results)
        | Q(result_id__in=finding_results)
        | Q(kind=kind, evidence_id=item_id),
        case=case,
        result__case=case,
        result__run__case=case,
    )
    yield "report", "", results
    yield "finding", "", findings
    yield "passage", "", passages
    from core.models import AnalysisReview, ImportantNote

    # Notes on replies can depend on another note in a different thread.
    # Reopen each saved reply through its normal citation checks in bounded pages.
    notes = (
        Q(item__evidence_kind=kind, item__evidence_id=item_id)
        | Q(item__finding_result__in=results)
        | Q(item__chat_turn__case=case, item__chat_turn__chat__case=case)
    )
    for child_kind, rows in children.items():
        notes |= Q(
            item__evidence_kind=child_kind, item__evidence_id__in=rows.values("pk")
        )
    yield "note", "", ImportantNote.objects.filter(notes, item__case=case)
    yield (
        "review",
        "",
        AnalysisReview.objects.filter(case=case, result__in=results).exclude(
            comment=""
        ),
    )


def _attachments(case, kind, calls):
    parent = "phone_call" if kind == "phone-call" else "facetime"
    return CallEvidenceAttachment.objects.filter(case=case, **{parent + "__in": calls})


def _affected_derivatives(case, refresh):
    kind, item_id = refresh.kind, refresh.source_key
    imports = _linked_inputs(case, kind, item_id)
    messages = scoped_evidence(case, "text-message").filter(imports["text-message"])
    yield "original", "text-message", messages
    trips = VehicleTrip.objects.none()
    children = {
        child_kind: scoped_evidence(case, child_kind).filter(condition)
        for child_kind, condition in imports.items()
        if kind == "document"
    }
    if kind in {"document", "vehicle-location"}:
        if children:
            observations = children["vehicle-location"]
            yield "original", "vehicle-location", observations
            for call_kind in CALL_KINDS:
                yield "original", call_kind, children[call_kind]
        else:
            observations = scoped_evidence(case, "vehicle-location").filter(pk=item_id)
        trips = VehicleTrip.objects.filter(
            case=case,
            vehicle__case=case,
            generation__case=case,
            sources__case=case,
            sources__input__case=case,
            sources__input__observation__in=observations,
        )
        yield "trip", "possible-trip", trips
    if kind in CALL_KINDS:
        yield "attachment", kind, _attachments(case, kind, [item_id])
    yield from _affected_analysis(case, refresh, trips, children)
    # Append phases so a stored document cursor still refers to the same surface.
    if children:
        for call_kind in CALL_KINDS:
            yield (
                "attachment",
                call_kind,
                _attachments(case, call_kind, children[call_kind]),
            )


def plan_refresh(index_id, token):
    """Read one page without holding the lock used by archive requests."""
    refresh = (
        HostedSearchRefresh.objects.filter(
            index_id=index_id,
            index__token=token,
            index__r2_bucket="",
            index__retired=False,
            superseded=False,
        )
        .select_related("index")
        .order_by("pk")
        .first()
    )
    if refresh is None:
        return None
    index = refresh.index
    if (
        due_deletions(
            HostedSearchItem.objects.filter(source__index=index), timezone.now()
        ).exists()
    ) or sources_with_receipts(index).filter(dirty=True).exists():
        return None
    return _refresh_page(refresh, active_case(index))


def _refresh_page(refresh, case):
    is_archived = (
        scoped_evidence(case, refresh.kind)
        .filter(pk=refresh.source_key)
        .values_list("is_archived", flat=True)
        .first()
    )
    if is_archived is not None:
        for phase, (surface, kind, records) in enumerate(
            _affected_derivatives(case, refresh)
        ):
            if phase != refresh.phase:
                continue
            ids = _page_keys(refresh, surface, kind, records, archived=is_archived)
            if len(ids) == REFRESH_LIMIT:
                refresh.cursor = ids[-1]
            else:
                refresh.phase += 1
                refresh.cursor = None
            if ids:
                return RefreshPage(refresh, surface, kind, is_archived, ids)
    return RefreshPage(refresh)


def _page_keys(refresh, surface, kind, records, *, archived):
    if archived:
        candidates = HostedSearchSource.objects.filter(
            index_id=refresh.index_id,
            surface=surface,
            kind=kind,
            source_key__in=records.order_by().values("pk"),
        )
        if refresh.cursor:
            candidates = candidates.filter(source_key__gt=refresh.cursor)
        return tuple(
            candidates.order_by("source_key").values_list("source_key", flat=True)[
                :REFRESH_LIMIT
            ]
        )
    if refresh.cursor:
        records = records.filter(pk__gt=refresh.cursor)
    return tuple(
        records.order_by("pk").values_list("pk", flat=True).distinct()[:REFRESH_LIMIT]
    )


def _discard_superseded(index):
    refresh = (
        HostedSearchRefresh.objects.filter(index=index, superseded=True)
        .order_by("pk")
        .first()
    )
    if refresh is None:
        return False
    expired = list(
        refresh.analysis_results.order_by("pk").values_list("pk", flat=True)[
            :REFRESH_LIMIT
        ]
    )
    if expired:
        refresh.analysis_results.filter(pk__in=expired).delete()
    else:
        refresh.delete()
    return True


def apply_refresh(index, case, page):
    """Commit a bounded page under the index lock after token verification."""
    pending = HostedSearchRefresh.objects.filter(index=index, superseded=False)
    if page is None:
        return pending.exists() or _discard_superseded(index)
    # An archive or restore supersedes the row and invalidates its in-flight page.
    if not pending.filter(pk=page.refresh.pk).exists():
        return True
    if not page.ids:
        pending.filter(pk=page.refresh.pk).update(superseded=True)
        return True
    if page.archived:
        affected = HostedSearchSource.objects.filter(
            index=index, surface=page.surface, kind=page.kind, source_key__in=page.ids
        )
        if (page.surface, page.kind) == conversations.MESSAGE:
            conversations.disband(index.pk, affected, withdraw=True)
        affected.exclude(dirty=True, offset=0).update(dirty=True, offset=0)
    else:
        current = material.rows(case, page.surface, page.kind).filter(pk__in=page.ids)
        insert_sources(
            index,
            page.surface,
            page.kind,
            list(current.order_by().values_list("pk", flat=True).distinct()),
            refresh=True,
        )
    page.refresh.save(update_fields=["phase", "cursor"])
    return True


@transaction.atomic
def refresh_evidence(case, kind, item_id, *, archived):
    index = (
        HostedSearchIndex.objects.select_for_update()
        .filter(case_key=case.pk, retired=False, r2_bucket="")
        .first()
    )
    if index is None:
        return

    original = scoped_evidence(case, kind).filter(pk=item_id)
    if not original.exists():
        return
    source = HostedSearchSource.objects.filter(
        index=index, surface="original", kind=kind, source_key=item_id
    )
    if archived:
        if kind == "text-message":
            conversations.disband(index.pk, source, withdraw=True)
        # Queued receipts can already exist remotely when the upload reply was lost.
        HostedSearchItem.objects.filter(source__in=source).exclude(
            status="delete"
        ).update(status="delete")
        source.filter(dirty=True).update(dirty=False)
    else:
        insert_sources(index, "original", kind, [item_id], refresh=True)
    if kind == "text-message":
        anchor = (
            original.filter(
                communication_context__isnull=True, screenshot_context__isnull=True
            )
            .only("sender_id", "recipient_id", "occurred_at")
            .first()
        )
        if anchor:
            conversations.manual_change(index, anchor)
    HostedSearchRefresh.objects.filter(
        index=index, kind=kind, source_key=item_id, superseded=False
    ).update(superseded=True)
    HostedSearchRefresh.objects.create(index=index, kind=kind, source_key=item_id)
    if needs_wakeup(index) or (archived and index.status == "failed"):
        index.failures = 0
        enqueue(index)
    elif archived and index.failures:
        index.failures = 0
        index.save(update_fields=["failures"])
