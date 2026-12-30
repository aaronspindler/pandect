"""Current, same-case sources for comparing three kinds of recorded time."""

from time import monotonic

from django.core.exceptions import ValidationError
from django.db.models import Exists, F, Q, Value
from django.http import Http404
from django.shortcuts import get_object_or_404

from core.analysis.errors import AnalysisError
from core.analysis.published import published_passages
from core.analysis.source_resolution import SourceResolutionCache, resolve_inputs
from core.evidence.queries import active_at_cutoff, in_intervals, scoped_evidence
from core.evidence.types import CALL_KINDS
from core.parsers import preview_slot
from core.storage import verify_file_contents
from document.analysis.presentation import current_statement_results, transaction_rows
from geo.trip_citations import citation_inputs, citation_trips
from geo.trip_processing import current_observation_trip_memberships

VERIFICATION_SECONDS = 5


def _statement(case, result_id):
    result = get_object_or_404(
        current_statement_results(case).select_related("run"),
        pk=result_id,
    )
    try:
        if any(source["kind"] != "document" for source in result.run.inputs):
            raise Http404
        # Verify actual file contents once, together with the clock exports.
        cache = SourceResolutionCache(case, active_only=True, check_files=False)
        sources = {
            str(source.item.pk): source.item
            for source in resolve_inputs(result.run, case, cache=cache)
        }
        rows = transaction_rows(result)
    except (
        AnalysisError,
        ValidationError,
        KeyError,
        TypeError,
        ValueError,
        IndexError,
        AttributeError,
    ):
        raise Http404("The saved statement review is unavailable.") from None
    return result, rows, sources


def _calls(case, kind):
    return active_at_cutoff(scoped_evidence(case, kind), kind, None).filter(
        Q(import_row__isnull=True)
        | Q(
            import_row__batch__status="completed",
            import_row__disposition="published",
            import_row__issue="",
            import_row__occurred_at=F("occurred_at"),
        ),
        occurred_at__isnull=False,
    )


def call_choices(case, intervals):
    choices = []
    for kind in CALL_KINDS:
        query = _calls(case, kind)
        if intervals is not None:
            query = query.filter(in_intervals("occurred_at", intervals))
        choices.append(
            query.order_by()
            .annotate(
                kind=Value(kind),
                at=F("occurred_at"),
                row=F("import_row__number"),
                export=F("import_row__batch__source_label"),
            )
            .values("pk", "title", "kind", "at", "row", "export")
        )
    return choices[0].union(*choices[1:], all=True).order_by("-at", "kind", "pk")


def _members(case, intervals=None):
    observations = active_at_cutoff(
        scoped_evidence(case, "vehicle-location"), "vehicle-location", None
    ).filter(
        Q(import_batch__isnull=True) | Q(import_batch__completed_at__isnull=False),
        observed_at__isnull=False,
    )
    if intervals is not None:
        observations = observations.filter(in_intervals("observed_at", intervals))
    return current_observation_trip_memberships(case, observations.values("pk")).filter(
        trip__in=citation_trips(case)
    )


def member_choices(case, intervals):
    return (
        _members(case, intervals)
        .select_related("trip__vehicle", "input__observation")
        .defer("input__observation__raw_row", "input__snapshot")
        .order_by("-input__observation__observed_at", "pk")
    )


def selected_call(case, key):
    kind, _, pk = key.partition(":")
    if kind not in CALL_KINDS:
        raise Http404
    try:
        call = get_object_or_404(
            _calls(case, kind).select_related(
                "import_row__batch__document", "sender", "recipient"
            ),
            pk=pk,
        )
    except ValidationError:
        raise Http404("Call unavailable.") from None
    return call


def selected_member(case, key):
    try:
        member = get_object_or_404(
            _members(case).select_related(
                "trip__vehicle",
                "trip__generation",
                "input__observation__import_batch__document",
            ),
            pk=key,
        )
        inputs = citation_inputs(case, member.trip)
        if member.input_id not in {source.pk for source in inputs}:
            raise Http404
    except ValidationError:
        raise Http404("Trip observation unavailable.") from None
    return member


def checked_sources(case, actor_id, result_id, call_key, member_key):
    result, rows, files = _statement(case, result_id)
    call = selected_call(case, call_key) if call_key else None
    member = selected_member(case, member_key) if call and member_key else None
    if call and call.import_row_id:
        export = call.import_row.batch.document
        files[str(export.pk)] = export
    if member and (batch := member.input.observation.import_batch):
        files[str(batch.document_id)] = batch.document
    try:
        with preview_slot(actor_id, case.pk):
            deadline = monotonic() + VERIFICATION_SECONDS
            for document in files.values():
                verify_file_contents(document, case.pk, deadline=deadline)
    except AnalysisError as error:
        if error.code == "preview_busy":
            raise
        raise Http404("Original unavailable.") from None
    recheck_selection(case, result, files, rows, call, member)
    return result, rows, files, call, member


def recheck_selection(case, result, documents, rows, call, member):
    """Check active versions after storage and again after waiting for a save lock."""
    active = scoped_evidence(case, "document").filter(
        Exists(
            current_statement_results(case).filter(
                pk=result.pk, run__status=result.run.status
            )
        ),
        pk__in=documents,
        is_archived=False,
    )
    if call:
        active = active.filter(
            Exists(
                _calls(case, call.communication_kind).filter(
                    pk=call.pk, sha256=call.sha256
                )
            )
        )
    if member:
        active = active.filter(
            Exists(_members(case).filter(pk=member.pk, input_id=member.input_id))
        )
    if not documents or set(active.values_list("pk", "sha256", "file")) != {
        (doc.pk, doc.sha256, doc.file.name) for doc in documents.values()
    }:
        raise Http404("The comparison has changed.")

    pages = {entry["index"]: entry for entry in rows.values()}
    passages = (
        published_passages(case)
        .filter(
            result=result,
            kind="document",
            attachment_id__isnull=True,
            item_index__in=pages,
        )
        .values_list("item_index", "evidence_id", "evidence_sha256", "anchors")
    )
    for index, key, checksum, anchors in passages:
        entry = pages.pop(index, None)
        if (
            not entry
            or entry["document_id"] != str(key)
            or entry["sha256"] != checksum
            or anchors != result.data["items"][index]["anchors"]
        ):
            raise Http404("Statement page unavailable.")
    if pages:
        raise Http404("Statement page unavailable.")
