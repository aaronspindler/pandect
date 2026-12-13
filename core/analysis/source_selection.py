"""Freeze bounded selections of originals, additions and exact derived versions."""

from collections import defaultdict
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import Http404

from core.analysis.errors import AnalysisError
from core.analysis.source_limits import check_material_size
from core.analysis.source_resolution import SourceResolutionCache, resolve_snapshots
from core.analysis.sources import source_id
from core.evidence.queries import scoped_evidence
from core.evidence.types import CALL_KINDS, KINDS
from core.models import AnalysisResult, AnalysisReview
from phone.models import CallEvidenceAttachment


def selection_uuid(value):
    try:
        return str(UUID(str(value)))
    except ValueError, TypeError, AttributeError:
        raise ValidationError("Choose a valid retained source.") from None


def selected_originals(case, selections):
    """Read fresh original identities by kind without loading bodies or files."""
    grouped = defaultdict(set)
    for choice in selections:
        grouped[choice["kind"]].add(selection_uuid(choice["id"]))
    originals = {}
    for kind, keys in grouped.items():
        fields = ("pk", "title", "is_archived", "sha256")
        if kind in CALL_KINDS:
            fields += ("import_row_id", "sender_id", "recipient_id")
        elif kind == "text-message":
            fields += ("recipient_id",)
        rows = scoped_evidence(case, kind).filter(pk__in=keys).only(*fields)
        originals.update(((kind, str(item.pk)), item) for item in rows)
    return originals


def selected_additions(case, selections, *, audio=None):
    """Index each addition under its exact case, parent kind and original."""
    ids = {
        selection_uuid(x["attachment_id"]) for x in selections if x.get("attachment_id")
    }
    rows = CallEvidenceAttachment.objects.filter(case=case, pk__in=ids)
    if audio is not None:
        rows = rows.exclude(**{"file" if audio else "transcript": ""})
    additions = {}
    for item in rows.only(
        "pk",
        "phone_call_id",
        "facetime_id",
        "sha256",
        "created_at",
        "original_filename",
    ):
        kind = "phone-call" if item.phone_call_id else "facetime"
        parent = item.phone_call_id or item.facetime_id
        additions[kind, str(parent), str(item.pk)] = item
    return additions


def accepted_reviews(case, versions, wanted=None):
    """Return the latest accepted review per candidate, scoped to this case."""
    latest = (
        AnalysisReview.objects.filter(case=case, result_id__in=versions)
        .order_by("result_id", "item_index", "-created_at", "pk")
        .distinct("result_id", "item_index")
    )
    if wanted is not None:
        latest = latest.filter(item_index__in={index for _, index in wanted})
    return {
        (str(pk), index): str(review)
        for pk, index, review, decision in latest.values_list(
            "result_id", "item_index", "pk", "decision"
        ).iterator(chunk_size=500)
        if decision == AnalysisReview.Decision.ACCEPTED
        and (wanted is None or (str(pk), index) in wanted)
    }


def _prior_versions(case, selections):
    """Identify versions and pin the latest accepted address review at submission."""
    ids = {selection_uuid(x["result_id"]) for x in selections if x.get("result_id")}
    results = AnalysisResult.objects.filter(case=case, run__case=case, pk__in=ids)
    operations = {
        str(pk): name for pk, name in results.values_list("pk", "run__operation")
    }
    geocodes = {pk for pk, op in operations.items() if op == "geocode_locations"}
    if not geocodes:
        return operations, {}, {}

    # A sole candidate can be selected implicitly. Never retain the full result
    # payloads for all selected versions at once.
    infer = set()
    wanted = set()
    for choice in selections:
        if not choice.get("result_id"):
            continue
        version = selection_uuid(choice["result_id"])
        if version not in geocodes:
            continue
        index = choice.get("geocode_candidate")
        if index is None:
            infer.add(version)
        elif type(index) is int:
            wanted.add((version, index))
    implicit = {}
    for pk, inputs, data in (
        results.filter(pk__in=infer)
        .values_list("pk", "run__inputs", "data")
        .iterator(chunk_size=1)
    ):
        sources = {
            entry["id"]: (entry["kind"], entry["evidence_id"]) for entry in inputs
        }
        for index, finding in enumerate(data.get("items", [])):
            if finding.get("values", {}).get("latitude") is None:
                continue
            for original in {
                sources[k] for k in finding.get("source_ids", []) if k in sources
            }:
                key = (str(pk), *original)
                implicit[key] = index if key not in implicit else None
    wanted.update(
        (pk, index) for (pk, _, _), index in implicit.items() if index is not None
    )
    return operations, implicit, accepted_reviews(case, geocodes, wanted)


def snapshot_source_references(
    case, selections, *, allowed_kinds=None, active_only=True, direct_messages=False
):
    """Freeze source identities without fetching retained bodies or transcripts."""
    if not 1 <= len(selections) <= settings.PANDECT_ANALYSIS_MAX_SOURCES:
        raise ValidationError("Select between 1 and 500 retained sources.")
    allowed = KINDS if allowed_kinds is None else allowed_kinds
    if any(choice["kind"] not in allowed for choice in selections):
        raise ValidationError(
            "This evidence type is not supported by the selected analysis."
        )
    originals = selected_originals(case, selections)
    additions = selected_additions(case, selections)
    operations, implicit, accepted = _prior_versions(case, selections)
    snapshots = []
    seen = set()
    for choice in selections:
        kind = choice["kind"]
        key = selection_uuid(choice["id"])
        item = originals.get((kind, key))
        if item is None:
            raise Http404("Evidence not found.")
        if active_only and item.is_archived:
            raise AnalysisError("source_archived")
        if direct_messages and kind == "text-message" and item.recipient_id is None:
            raise AnalysisError("direct_messages_required")
        attachment_id = (
            selection_uuid(choice["attachment_id"])
            if choice.get("attachment_id")
            else None
        )
        attachment = additions.get((kind, key, attachment_id))
        if attachment_id and attachment is None:
            raise Http404("Source not found.")
        result_id = (
            selection_uuid(choice["result_id"]) if choice.get("result_id") else None
        )
        candidate = choice.get("geocode_candidate")
        if candidate is not None and type(candidate) is not int:
            raise AnalysisError("ambiguous_geocode")
        identity_candidate = None
        review_id = None
        if result_id:
            if result_id not in operations:
                raise AnalysisError("source_unavailable")
            if operations[result_id] == "geocode_locations":
                identity_candidate = (
                    candidate
                    if candidate is not None
                    else implicit.get((result_id, kind, key))
                )
                review_id = accepted.get((result_id, identity_candidate))
        identity = (kind, str(item.pk), attachment_id, result_id, identity_candidate)
        if identity in seen:
            raise ValidationError("Choose each source once.")
        seen.add(identity)
        snapshots.append(
            {
                "geocode_candidate": choice.get("geocode_candidate"),
                "id": source_id(choice),
                "kind": kind,
                "evidence_id": str(item.pk),
                "attachment_id": attachment_id,
                "result_id": result_id,
                "review_id": review_id,
                "sha256": attachment.sha256 if attachment else item.sha256,
                **(
                    {
                        "call_person_ids": [
                            str(person) if person is not None else None
                            for person in (item.sender_id, item.recipient_id)
                        ]
                    }
                    if kind in CALL_KINDS and item.import_row_id
                    else {}
                ),
            }
        )
    return snapshots


def snapshot_and_resolve_sources(
    case, selections, *, allowed_kinds=None, active_only=True
):
    """Freeze a bounded selection and return its verified source versions."""
    check_material_size(case, selections)
    snapshots = snapshot_source_references(
        case, selections, allowed_kinds=allowed_kinds, active_only=active_only
    )
    return snapshots, resolve_snapshots(
        snapshots, case, cache=SourceResolutionCache(case, active_only=active_only)
    )


def snapshot_sources(case, selections, *, allowed_kinds=None):
    """Validate and freeze a bounded selection for runs or saved collections."""
    snapshots, _ = snapshot_and_resolve_sources(
        case, selections, allowed_kinds=allowed_kinds, active_only=False
    )
    return snapshots
