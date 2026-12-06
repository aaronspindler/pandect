"""Freeze one contact's outgoing originals and independent writing from the case."""

from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Count, F, Q, Window
from django.db.models.functions import Length, Mod, RowNumber, Trim

from cases.models import CaseActivity
from core.analysis.errors import AnalysisError
from core.analysis.source_limits import payload_bytes
from core.evidence.queries import scoped_evidence
from people.models import Person
from text.analysis.attributed_sources import (
    MAX_WRITING_MESSAGES,
    message_snapshot,
    verify_membership,
    writing_originals,
)

OPERATION = "contact_writing_search"
REFERENCE_MESSAGES = 72
REFERENCE_CHARACTERS = 2048
MAX_SAMPLE_CHARACTERS = 65_536


def _id(value):
    try:
        return UUID(str(value))
    except ValueError, TypeError:
        raise ValidationError("Choose a contact or message in this case.") from None


def identified_groups(case, originals):
    # writing_originals already checks the primary group's source document,
    # case and checksum. Import attribution must also stay inside this case.
    return (
        originals.filter(
            Q(communication_context__import_run__isnull=True)
            | Q(communication_context__import_run__case=case),
            recipient__isnull=True,
            communication_context__message_id=F("pk"),
        )
        .annotate(thread=Trim("communication_context__native_thread_id"))
        .exclude(thread="")
    )


def _independent_references(case, originals, sample, contact):
    # Exclude replies in every studied direct conversation, even when the
    # investigator selects just one message or uses an entire contact history.
    peers = sample.filter(recipient__isnull=False).order_by().values("recipient_id")
    references = originals.exclude(sender_id=contact).exclude(
        recipient_id=contact, sender_id__in=peers
    )
    groups = sample.filter(recipient__isnull=True)
    if groups.exists():
        studied = identified_groups(case, groups).order_by()
        if groups.exclude(pk__in=studied.values("pk")).exists():
            # An unidentified studied group might be any of the reference groups.
            return references.filter(recipient__isnull=False)
        other_groups = identified_groups(case, originals).exclude(
            thread__in=studied.values("thread")
        )
        references = references.filter(
            Q(recipient__isnull=False) | Q(pk__in=other_groups.order_by().values("pk"))
        )
    return references


def prepare_contact_search(
    case, *, contact_id, peer_id=None, message_ids=None, ruled_out_ids=()
):
    activity = CaseActivity.objects.filter(case=case).values_list("evidence", "people")
    revision = activity.get()
    contact = _id(contact_id)
    peer = _id(peer_id) if peer_id is not None else None
    roster = list(
        Person.objects.filter(case=case)
        .order_by("pk")
        .values_list("pk", flat=True)[: MAX_WRITING_MESSAGES + 2]
    )
    if contact not in roster or (peer is not None and peer not in roster):
        raise ValidationError("Choose participants from this case.")
    if len(roster) - 1 > MAX_WRITING_MESSAGES:
        raise ValidationError(
            "This case exceeds the case-wide writing comparison limit of 10,000 "
            "other people."
        )
    ruled_out = {_id(value) for value in ruled_out_ids}
    candidates = set(roster) - {contact}
    if not ruled_out <= candidates:
        raise ValidationError("Choose other people from this case to rule out.")
    if ruled_out and ruled_out == candidates:
        raise ValidationError("Leave at least one person in the comparison.")
    candidates -= ruled_out
    active = scoped_evidence(case, "text-message").filter(
        is_archived=False, sender_id=contact, voice_note__isnull=True
    )
    originals = writing_originals(case)
    sample = originals.filter(sender_id=contact)
    if peer:
        sample = sample.filter(recipient_id=peer)
        active = active.filter(recipient_id=peer)
    skipped = 0
    if message_ids is None:
        skipped = active.exclude(
            image_source_anchor__isnull=True, screenshot_context__isnull=True
        ).count()
    else:
        if not 1 <= len(message_ids) <= MAX_WRITING_MESSAGES:
            raise ValidationError(
                "Select between 1 and 10,000 outgoing original messages."
            )
        ids = {_id(value) for value in message_ids}
        if len(ids) != len(message_ids):
            raise ValidationError("Select each message only once.")
        sample = sample.filter(pk__in=ids)
        if sample.count() != len(ids):
            raise AnalysisError("source_unavailable")
    selected = list(
        sample.order_by("occurred_at", "pk").values_list("pk", "sha256")[
            : MAX_WRITING_MESSAGES + 1
        ]
    )
    if not selected:
        raise ValidationError(
            "No eligible outgoing original text messages were selected."
        )
    if (
        len(selected) > MAX_WRITING_MESSAGES
        or payload_bytes(sample, "body") > settings.PANDECT_ANALYSIS_MAX_BYTES
    ):
        raise ValidationError(
            "The selected writing exceeds 10,000 messages or the analysis byte "
            "limit. Select fewer messages."
        )
    if (
        sample.alias(chars=Length("body"))
        .filter(chars__gt=MAX_SAMPLE_CHARACTERS)
        .exists()
    ):
        raise ValidationError(
            "An outgoing message exceeds 65,536 characters. Choose a selection "
            "without that message."
        )
    snapshots = [message_snapshot(pk, checksum) for pk, checksum in selected]
    independent = _independent_references(case, originals, sample, contact)
    if ruled_out:
        independent = independent.exclude(sender_id__in=ruled_out)
    counts = dict(
        independent.order_by().values_list("sender_id").annotate(n=Count("pk"))
    )
    # At most 10,000 reference originals in total. Every writer with eligible
    # material receives the same maximum; no alphabetical or first-page cutoff.
    short = independent.alias(chars=Length("body")).filter(
        chars__lte=REFERENCE_CHARACTERS
    )
    writers = short.order_by().values("sender_id").distinct().count()
    limit = min(REFERENCE_MESSAGES, MAX_WRITING_MESSAGES // max(1, writers))
    references = (
        short.annotate(
            position=Window(
                RowNumber(),
                partition_by=F("sender_id"),
                order_by=[F("occurred_at").asc(nulls_last=True), F("pk").asc()],
            ),
            total=Window(Count("pk"), partition_by=F("sender_id")),
        )
        .alias(slot=Mod((F("position") - 1) * limit, F("total")))
        .filter(slot__lt=limit)
        .order_by("sender_id", "position")
    )
    snapshots.extend(
        message_snapshot(pk, checksum)
        for pk, checksum in references.values_list("pk", "sha256").iterator(
            chunk_size=500
        )
    )
    scope = {
        "version": 1,
        "contact_id": str(contact),
        "peer_id": str(peer) if peer else None,
        "sample_count": len(selected),
        "sample_skipped": skipped,
        "whole": message_ids is None,
        "reference_limit": limit,
        "candidates": {str(pk): counts.get(pk, 0) for pk in roster if pk in candidates},
    }
    if ruled_out:
        scope["ruled_out_ids"] = sorted(map(str, ruled_out))
    if activity.get() != revision:
        raise ValidationError(
            "The case changed during selection. Review the messages and try again."
        )
    return scope, snapshots


def check_contact_membership(case, scope, snapshots):
    """Recheck the frozen sample and reference roles without selecting new material."""
    count = scope["sample_count"]
    sample_ids = [row["evidence_id"] for row in snapshots[:count]]
    ref_ids = [row["evidence_id"] for row in snapshots[count:]]
    originals = writing_originals(case)
    sample = originals.filter(pk__in=sample_ids, sender_id=scope["contact_id"])
    if scope["peer_id"]:
        sample = sample.filter(recipient_id=scope["peer_id"])
    if not count or sample.count() != count:
        raise AnalysisError("source_changed")
    references = _independent_references(case, originals, sample, scope["contact_id"])
    if references.filter(
        pk__in=ref_ids, sender_id__in=scope["candidates"]
    ).count() != len(ref_ids):
        raise AnalysisError("source_changed")


def freeze_contact_request(case, parameters, selections, previous, existing):
    if previous:
        scope = previous.parameters.get("writing_scope")
        if (
            previous.operation != OPERATION
            or previous.parameters != parameters
            or not scope
        ):
            raise AnalysisError("source_changed")
        verify_membership(case, scope, previous.inputs)
        return scope, previous.inputs
    options = parameters.copy()
    ruled_out = options.pop("ruled_out_ids", [])
    if (
        set(options) != {"contact_id", "peer_id", "whole"}
        or not isinstance(ruled_out, list)
        or len(ruled_out) > MAX_WRITING_MESSAGES
        or type(parameters["whole"]) is not bool
        or (parameters["whole"] and selections)
    ):
        raise ValidationError("Choose a contact through Find similar writers.")
    if existing:
        # A resubmitted form opens its original receipt, even after another
        # import adds eligible writing. An explicitly new search uses fresh sources.
        scope = existing.parameters.get("writing_scope", {})
        if (
            existing.operation != OPERATION
            or any(scope.get(key) != value for key, value in options.items())
            or scope.get("ruled_out_ids", [])
            != sorted({str(_id(v)) for v in ruled_out})
            or (
                not parameters["whole"]
                and sorted(str(_id(value)) for value in selections)
                != sorted(
                    row["evidence_id"]
                    for row in existing.inputs[: scope["sample_count"]]
                )
            )
        ):
            raise ValidationError(
                "This submission was already used for different analysis settings."
            )
        return scope, existing.inputs
    return prepare_contact_search(
        case,
        contact_id=parameters["contact_id"],
        peer_id=parameters["peer_id"],
        message_ids=None if parameters["whole"] else selections,
        ruled_out_ids=ruled_out,
    )


def start_contact_search(
    actor,
    case_id,
    *,
    contact_id,
    peer_id=None,
    message_ids=None,
    ruled_out_ids=(),
    submission_id=None,
):
    from core.analysis.services import start_run

    return start_run(
        actor,
        case_id,
        OPERATION,
        [] if message_ids is None else list(message_ids),
        parameters={
            "contact_id": str(contact_id),
            "peer_id": str(peer_id) if peer_id else None,
            "whole": message_ids is None,
            "ruled_out_ids": sorted({str(_id(value)) for value in ruled_out_ids}),
        },
        submission_id=submission_id,
    )


def analyze_contact_search(
    case, scope, snapshots, update_progress=lambda progress: None
):
    from text.analysis.contact_search_score import score_contact_search

    check_contact_membership(case, scope, snapshots)
    return score_contact_search(case, scope, snapshots, update_progress)
