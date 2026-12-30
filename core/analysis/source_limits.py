"""Bound private material in PostgreSQL before hydrating analysis inputs."""

from collections import defaultdict

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Func, IntegerField, Sum, TextField
from django.db.models.functions import Cast, Length

from core.analysis.sources import source_id
from core.evidence.queries import scoped_evidence
from core.evidence.types import COMMUNICATION_KINDS, KINDS, LOCATION_KINDS
from core.models import AnalysisResult
from phone.models import CallEvidenceAttachment
from text.analysis import passages

MODEL_WINDOW = {"count": 20, "characters": 16_000}
WORDING_WINDOW = {"count": passages.MAX_SOURCES, "characters": passages.MAX_CHARACTERS}


def text_groups(entries, *, count=None, characters=1_000_000):
    """Group whole originals by length, leaving an oversized one intact for review."""
    limit = settings.PANDECT_ANALYSIS_MAX_SOURCES
    count = min(count, limit) if count is not None else limit
    group, size = [], 0
    for choice, length in entries:
        if group and (len(group) >= count or size + length > characters):
            yield group
            group, size = [], 0
        group.append(choice)
        size += length
    if group:
        yield group


def payload_bytes(rows, *fields):
    """Measure uncompressed payloads in PostgreSQL before loading any into Python."""
    lengths = [
        Func(
            Cast(field, TextField()),
            function="octet_length",
            output_field=IntegerField(),
        )
        for field in fields
    ]
    return rows.aggregate(total=sum(Sum(length, default=0) for length in lengths))[
        "total"
    ]


def check_operation_source_limits(case, operation, parameters, selections):
    from core.analysis.operations import OPERATIONS
    from phone.analysis.screenshot_messages import OPERATION, validate_selection

    if operation == "email_attachments":
        from document.analysis import attachments

        if not 2 <= len(selections) <= 1 + attachments.MAX_EMAILS:
            raise ValidationError(attachments.SELECTION_ERROR)

    if operation == "travel_history":
        from document.analysis import travel

        if not 2 <= len(selections) <= travel.MAX_EMAILS or any(
            s["kind"] != "document"
            or s.get("result_id")
            or s.get("attachment_id")
            or s.get("geocode_candidate") is not None
            for s in selections
        ):
            raise ValidationError(travel.SELECTION)

    if operation in {"email_references", "exhibit_inventory"}:
        from document.analysis.references import check_count

        check_count(operation, len(selections))

    if operation == "source_dependence":
        from core.analysis.source_dependence import MAX_ORIGINALS

        if not 2 <= len(selections) <= MAX_ORIGINALS:
            raise ValidationError(f"Choose 2–{MAX_ORIGINALS} different originals.")

    if operation == "pair_authorship":
        from text.analysis.pair_comparison import selected_groups
        from text.analysis.pair_methods import MAX_DOCUMENT_CHARS

        selected_groups(
            parameters,
            [s["id"] if "evidence_id" in s else source_id(s) for s in selections],
        )
        for kind in ("text", "text-message"):
            ids = [
                s.get("evidence_id") or s["id"] for s in selections if s["kind"] == kind
            ]
            originals = scoped_evidence(case, kind).filter(pk__in=ids)
            if (
                originals.annotate(n=Length("body"))
                .filter(n__gt=MAX_DOCUMENT_CHARS)
                .exists()
            ):
                raise ValidationError(
                    f"Each original can have up to {MAX_DOCUMENT_CHARS:,} characters."
                )
    if operation == "droid_report":
        from document.analysis import droid

        if not 2 <= len(selections) <= 1 + droid.MAX_ORIGINALS:
            raise ValidationError(droid.SELECTION_ERROR)
    if operation == "recording_comparison" and len(selections) != 2:
        raise ValidationError("Choose exactly two recordings or two saved transcripts.")
    if operation == OPERATION:
        validate_selection(parameters, selections)
    if operation == "event_notices" and (
        len(selections) != 2
        or any(
            s["kind"] != "text"
            or s.get("result_id")
            or s.get("attachment_id")
            or s.get("geocode_candidate") is not None
            for s in selections
        )
    ):
        raise ValidationError("Choose exactly two original public post excerpts.")
    if operation == "document_comparison" and len(selections) != 2:
        raise ValidationError("Choose text from two different PDFs.")
    if operation == "text_topics" and parameters.get("_search_generation") == "briefs":
        # The section reader bounds its substring and verifies one source.
        if len(selections) != 1:
            raise ValidationError("A document brief section requires one original.")
        return
    if operation == "bagit_receipt" and (
        len(selections) != 1
        or selections[0]["kind"] != "document"
        or selections[0].get("result_id")
        or selections[0].get("attachment_id")
        or selections[0].get("geocode_candidate") is not None
    ):
        raise ValidationError("Choose one original BagIt ZIP document.")
    if operation == "qr_codes" and (
        len(selections) != 1
        or selections[0]["kind"] != "image"
        or selections[0].get("result_id")
        or selections[0].get("attachment_id")
    ):
        raise ValidationError("Choose one original image to read QR codes.")
    specification = OPERATIONS.get(operation)
    if operation == "image_similarity":
        from image.analysis import similarity

        similarity.validate_selection(case, selections)
    text_ids = (
        parameters.get("text_source_ids", [])
        if operation == "question_synthesis"
        else None
    )
    check_material_size(
        case,
        selections,
        text_limit=specification.max_text_characters if specification else None,
        text_source_ids=[str(value) for value in text_ids]
        if isinstance(text_ids, list)
        else None,
    )


def check_material_size(case, selections, *, text_limit=None, text_source_ids=None):
    """Return bounded bytes for material loaded during source resolution."""
    if not 1 <= len(selections) <= settings.PANDECT_ANALYSIS_MAX_SOURCES:
        raise ValidationError("Choose between 1 and 500 retained sources.")
    by_kind = defaultdict(set)
    attachments = set()

    # Before snapshotting, "id" identifies the original. On a frozen snapshot
    # it identifies a virtual source and "evidence_id" identifies the original.
    def collect(entries):
        for entry in entries:
            kind = entry["kind"]
            if kind not in KINDS:
                raise ValidationError("Choose available sources in this case.")
            by_kind[kind].add(entry.get("evidence_id") or entry["id"])
            if addition := entry.get("attachment_id"):
                attachments.add(addition)
        if (
            max(sum(map(len, by_kind.values())), len(attachments))
            > settings.PANDECT_ANALYSIS_MAX_SOURCES
        ):
            raise ValidationError(
                "Too many contributing originals. Choose fewer source versions."
            )

    limit = settings.PANDECT_ANALYSIS_MAX_BYTES

    def check(total):
        if total > limit:
            raise ValidationError(
                "The retained material exceeds the input limit. Choose fewer sources.",
                code="source_material_limit",
            )

    collect(selections)
    if text_limit is not None:
        check_original_text_size(case, selections, text_limit, text_source_ids)
    result_ids = {entry["result_id"] for entry in selections if entry.get("result_id")}
    total = 0
    if result_ids:
        results = AnalysisResult.objects.filter(
            case=case, run__case=case, pk__in=result_ids
        )
        total = payload_bytes(results, "data", "run__inputs", "run__parameters")
        check(total)
        for entries in results.values_list("run__inputs", flat=True).iterator(
            chunk_size=25
        ):
            collect(entries)
    if attachments:
        total += payload_bytes(
            CallEvidenceAttachment.objects.filter(case=case, pk__in=attachments),
            "transcript",
        )
        check(total)
    for kind, ids in by_kind.items():
        fields = ["description", "source_description"]
        if kind in ("text", "text-message"):
            fields.append("body")
        if kind in COMMUNICATION_KINDS:
            fields.extend(
                (
                    "sender__notes",
                    "recipient__notes",
                    "sender__address",
                    "recipient__address",
                )
            )
        if kind in LOCATION_KINDS:
            fields.append("address")
        if kind == "vehicle-location":
            fields.append("raw_row")
        total += payload_bytes(scoped_evidence(case, kind).filter(pk__in=ids), *fields)
        check(total)
    return total


def check_original_text_size(case, selections, limit, text_source_ids):
    """Check ordinary selected text without reading bodies into Python."""
    originals = defaultdict(set)
    attachments = set()
    selected = None if text_source_ids is None else set(text_source_ids)
    for entry in selections:
        if entry.get("result_id"):
            continue
        if "evidence_id" in entry:
            source_key, original_key = entry["id"], entry["evidence_id"]
        else:
            source_key, original_key = source_id(entry), entry["id"]
        if selected is not None and source_key not in selected:
            continue
        if entry["kind"] in ("text", "text-message"):
            originals[entry["kind"]].add(original_key)
        elif addition := entry.get("attachment_id"):
            attachments.add(addition)
    total = 0
    for kind, ids in originals.items():
        total += (
            scoped_evidence(case, kind)
            .filter(pk__in=ids)
            .aggregate(characters=Sum(Length("body"), default=0))["characters"]
        )
    if attachments:
        total += CallEvidenceAttachment.objects.filter(
            case=case, pk__in=attachments
        ).aggregate(characters=Sum(Length("transcript"), default=0))["characters"]
    if total > limit:
        raise ValidationError(
            f"The selected sources exceed {limit:,} characters. "
            "Choose fewer or shorter sources.",
            code="source_material_limit",
        )
