"""Freeze a case writing comparison without sampling the reference corpus."""

from itertools import batched
from json import dumps
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import F
from django.db.models.functions import Trim

from cases.models import CaseActivity
from core.analysis.errors import AnalysisError
from people.models import Person
from text.analysis.attributed_sources import (
    MAX_WRITING_MESSAGES,
    confirmed_writing_originals,
    message_snapshot,
)
from text.analysis.contact_search import MAX_SAMPLE_CHARACTERS

OPERATION = "full_writing_search"
SCOPE_VERSION = 2


def _identifier(value):
    try:
        return str(UUID(str(value)))
    except TypeError, ValueError:
        raise ValidationError("Choose writing and people from this case.") from None


def _optional_id(value):
    return _identifier(value) if value is not None else None


def _selections(values):
    if not isinstance(values, (list, tuple)) or len(values) > MAX_WRITING_MESSAGES:
        raise ValidationError(f"Choose up to {MAX_WRITING_MESSAGES:,} selections.")
    ids = [_identifier(value) for value in values]
    if len(set(ids)) != len(ids):
        raise ValidationError("Choose each source only once.")
    return ids


def _request(parameters, selections):
    if set(parameters) != {
        "contact_id",
        "peer_id",
        "whole",
        "pasted_text",
        "passage_ids",
        "origin_message_id",
        "origin_source",
        "ruled_out_ids",
    }:
        raise ValidationError("Choose writing through Find similar writers.")
    contact = _optional_id(parameters["contact_id"])
    peer = _optional_id(parameters["peer_id"])
    whole = parameters["whole"]
    paste = parameters["pasted_text"]
    origin_message = _optional_id(parameters["origin_message_id"])
    origin_source = parameters["origin_source"]
    ids = _selections(selections)
    passages = _selections(parameters["passage_ids"])
    if (
        not isinstance(paste, str)
        or len(paste) > MAX_SAMPLE_CHARACTERS
        or "\0" in paste
        or (paste and not paste.strip())
        or type(whole) is not bool
        or (peer is not None and (contact is None or peer == contact))
        or (origin_message and origin_source)
        or (whole and (not contact or ids or passages))
        or (paste and (contact or whole or ids or passages))
        or (not paste and (origin_message or origin_source))
        or (not paste and not (whole or ids or passages))
        or len(ids) + len(passages) > MAX_WRITING_MESSAGES
    ):
        raise ValidationError(
            "Choose one pasted sample or one writer’s original communications."
        )
    if origin_source is not None:
        if (
            not isinstance(origin_source, (list, tuple))
            or len(origin_source) != 2
            or origin_source[0] not in {"text", "passage"}
        ):
            raise ValidationError("Choose an original source from this case.")
        origin_source = [origin_source[0], _identifier(origin_source[1])]
    return {
        "contact_id": contact,
        "peer_id": peer,
        "whole": whole,
        "pasted_text": paste,
        "passage_ids": passages,
        "origin_message_id": origin_message,
        "origin_source": origin_source,
        "ruled_out_ids": sorted(_selections(parameters["ruled_out_ids"])),
    }, ids


def _message_inventory(messages):
    # Callers use confirmed_writing_originals, which checks import lineage.
    rows = messages.annotate(
        writing_thread=Trim("communication_context__native_thread_id")
    ).order_by(F("occurred_at").asc(nulls_last=True), "pk")
    for pk, checksum, sender, recipient, group in rows.values_list(
        "pk", "sha256", "sender_id", "recipient_id", "writing_thread"
    ).iterator(chunk_size=500):
        author = str(sender)
        if recipient:
            context = ["direct", *sorted((author, str(recipient)))]
        elif group:
            context = ["group", group]
        else:
            context = ["unidentified group"]
        yield message_snapshot(pk, checksum) | {
            "writer": author,
            "context": context,
            "writing_type": "Messages",
            "attribution": "recorded",
        }


def _written_snapshot(snapshot):
    return snapshot | {
        "writer": snapshot["written"]["person_id"],
        "context": [snapshot["kind"], snapshot["evidence_id"]],
        "writing_type": snapshot["written"]["source_type"],
        "attribution": snapshot["written"]["attribution"],
    }


def _name_mask(people):
    return sorted(
        {
            part.strip()
            for _, first, last in people
            for part in (first, last)
            if part.strip()
        }
    )


def _manifest(case, request, ids):
    from text.analysis.written_communication import (
        get_writing_source,
        iter_written_reference_snapshots,
    )

    activity = CaseActivity.objects.filter(case=case).values_list("evidence", "people")
    revision = activity.get()
    people = list(
        Person.objects.filter(case=case).values_list("pk", "first_name", "last_name")
    )
    roster = {str(pk) for pk, _, _ in people}
    contact, peer = request["contact_id"], request["peer_id"]
    if (
        not set(request["ruled_out_ids"]) <= roster
        or (contact is not None and contact not in roster)
        or (peer is not None and peer not in roster)
    ):
        raise ValidationError("Choose people from this case.")

    messages = confirmed_writing_originals(case).filter(voice_note__isnull=True)
    selected = messages.none()
    if request["whole"]:
        selected = messages.filter(sender_id=contact)
    elif ids:
        selected = messages.filter(pk__in=ids)
        if selected.count() != len(ids):
            raise AnalysisError("source_unavailable")
    if peer:
        selected = selected.filter(recipient_id=peer)
        if ids and selected.count() != len(ids):
            raise ValidationError("Choose messages from the selected conversation.")

    sample = list(
        _message_inventory(selected)
        if not request["whole"]
        else _limited_sample(selected)
    )
    passages = request["passage_ids"]
    if passages:
        attributed = {
            row["written"]["attribution_id"]: _written_snapshot(row)
            for row in iter_written_reference_snapshots(case, attribution_ids=passages)
        }
        if set(attributed) != set(passages):
            raise AnalysisError("source_unavailable")
        sample += [attributed[pk] for pk in passages]
    authors = {row["writer"] for row in sample}
    if not request["pasted_text"]:
        if len(authors) != 1 or (contact is not None and authors != {contact}):
            raise ValidationError("Choose original writing from one attributed person.")
        contact = next(iter(authors))
    candidates = roster - {contact} - set(request["ruled_out_ids"])
    if not candidates:
        raise ValidationError("Leave at least one person in the comparison.")

    origins = []
    if origin := request["origin_message_id"]:
        origins = list(_message_inventory(messages.filter(pk=origin)))
        if not origins:
            raise AnalysisError("source_unavailable")
    elif origin := request["origin_source"]:
        origins = [_written_snapshot(get_writing_source(case, *origin).snapshot())]
    disputed = {tuple(row["context"]) for row in sample + origins}
    excluded_sources = {
        key
        for key in disputed
        if key[0] not in {"direct", "group", "unidentified group"}
    }
    counts = dict.fromkeys(sorted(candidates), 0)
    inputs = []
    manifest_size = 0

    def keep(row, role):
        nonlocal manifest_size
        row = row | {"writing_role": role}
        manifest_size += len(dumps(row, ensure_ascii=False).encode("utf-8")) + 2
        if manifest_size > settings.PANDECT_ANALYSIS_MAX_BYTES:
            raise ValidationError(
                "This case’s writing inventory exceeds the analysis capacity."
            )
        inputs.append(row)

    for row in sample:
        keep(row, "sample")
    for row in origins:
        keep(row, "origin")

    for row in _message_inventory(messages.filter(sender_id__in=candidates)):
        context = tuple(row["context"])
        is_group = context[0] in {"group", "unidentified group"}
        if context in disputed or (is_group and ("unidentified group",) in disputed):
            continue
        counts[row["writer"]] += 1
        keep(row, "reference")
    for snapshot in iter_written_reference_snapshots(case, excluded=excluded_sources):
        row = _written_snapshot(snapshot)
        if row["writer"] in candidates:
            counts[row["writer"]] += 1
            keep(row, "reference")

    if activity.get() != revision:
        raise ValidationError("The case changed while selecting writing. Try again.")
    scope = request | {
        "version": SCOPE_VERSION,
        "sample_count": len(sample),
        "candidates": counts,
        "masked_names": _name_mask(people),
    }
    return scope, inputs


def _limited_sample(selected):
    if selected.count() > MAX_WRITING_MESSAGES:
        raise ValidationError(
            f"Choose up to {MAX_WRITING_MESSAGES:,} disputed messages per run."
        )
    return _message_inventory(selected)


def freeze_full_writing_request(case, parameters, selections, previous, existing):
    if previous is not None:
        if previous.operation != OPERATION or previous.parameters != parameters:
            raise AnalysisError("source_changed")
        scope = previous.parameters.get("writing_scope", {})
        if scope.get("version") != SCOPE_VERSION:
            raise AnalysisError("source_changed")
        verify_full_membership(case, previous.inputs)
        if "masked_names" not in scope:
            prior_scope = (
                existing.parameters.get("writing_scope", {}) if existing else {}
            )
            names = prior_scope.get("masked_names")
            if names is None:
                roster = set(scope["candidates"]) | set(scope["ruled_out_ids"])
                roster.update(
                    row["writer"] for row in previous.inputs[: scope["sample_count"]]
                )
                names = _name_mask(
                    Person.objects.filter(case=case, pk__in=roster).values_list(
                        "pk", "first_name", "last_name"
                    )
                )
            scope = scope | {"masked_names": names}
        return scope, previous.inputs

    request, ids = _request(parameters, selections)
    if existing is not None:
        scope = existing.parameters.get("writing_scope", {})
        samples = [
            row["evidence_id"]
            for row in existing.inputs[: scope.get("sample_count", 0)]
            if row["kind"] == "text-message"
        ]
        if (
            existing.operation != OPERATION
            or any(scope.get(key) != value for key, value in request.items())
            or (not request["whole"] and sorted(samples) != sorted(ids))
        ):
            raise ValidationError(
                "This submission was already used for different settings."
            )
        return scope, existing.inputs
    return _manifest(case, request, ids)


def start_full_writing_search(
    actor,
    case_id,
    *,
    contact_id=None,
    peer_id=None,
    message_ids=None,
    passage_ids=(),
    pasted_text="",
    origin_message_id=None,
    origin_source=None,
    ruled_out_ids=(),
    submission_id=None,
):
    from core.analysis.services import start_run

    return start_run(
        actor,
        case_id,
        OPERATION,
        [_identifier(pk) for pk in message_ids or ()],
        parameters={
            "contact_id": _optional_id(contact_id),
            "peer_id": _optional_id(peer_id),
            "whole": bool(contact_id and message_ids is None and not passage_ids),
            "pasted_text": pasted_text,
            "passage_ids": [_identifier(pk) for pk in passage_ids],
            "origin_message_id": _optional_id(origin_message_id),
            "origin_source": (
                [origin_source[0], _identifier(origin_source[1])]
                if origin_source
                else None
            ),
            "ruled_out_ids": [_identifier(pk) for pk in ruled_out_ids],
        },
        submission_id=submission_id,
    )


def verify_full_membership(case, inputs, *, saved=False):
    """Reopen exact source identities and author assignments scoped to the case."""
    from text.analysis.full_writing_score import _originals

    originals = confirmed_writing_originals(case).filter(voice_note__isnull=True)
    for batch in batched(inputs, 500, strict=False):
        messages = {
            row["evidence_id"]: row for row in batch if row["kind"] == "text-message"
        }
        if messages:
            current = {
                row["evidence_id"]: row
                for row in _message_inventory(originals.filter(pk__in=messages))
            }
            if any(
                key not in current
                or any(
                    current[key][field] != row[field]
                    for field in ("sha256", "writer", "context")
                )
                for key, row in messages.items()
            ):
                raise AnalysisError("source_changed")
        for _ in _originals(case, batch, saved=saved):
            pass


def analyze_full_writing_search(case, scope, inputs, update_progress):
    from text.analysis.full_writing_score import score_full_writing

    return score_full_writing(case, scope, inputs, update_progress)
