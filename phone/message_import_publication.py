"""Stage and reconcile reviewed message imports for atomic worker publication."""

import gzip
import json
import re
from datetime import timedelta
from itertools import groupby
from tempfile import TemporaryFile
from uuid import UUID, uuid5

from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils.dateparse import parse_datetime

from cases.permissions import get_case
from core.analysis.errors import AnalysisError
from core.analysis.operations import OPERATIONS
from core.evidence.queries import scoped_evidence
from core.evidence.source_clocks import DATE_ONLY_MESSAGE_PATTERN
from core.models import AnalysisRun
from core.storage import canonical_bytes, storage_identity
from people.models import Person
from phone.analysis.deterministic import message_html
from phone.analysis.deterministic.imessage import (
    CONTEXT_FIELDS,
    DATE_BOUND_FIELDS,
    confirmation_id,
    confirmed_people,
    iter_import_rows,
    message_import_roles,
    prepare_import,
)
from phone.message_csv import (
    IMESSAGE_FORMATS,
    WHATSAPP_PARSER_VERSION,
    imported_message_time,
    message_uuid_key,
    source_row_description,
)
from phone.models import (
    CommunicationContext,
    MessageImageAttachment,
    TextMessageEvidence,
)

MAX_PUBLICATION_BYTES = 192 * 1024 * 1024
BATCH_SIZE = 500
BATCH_CHARS = 2 * 1024 * 1024


def stage_import(sources, parameters):
    """Prepare a verified local spool, handing its open file to the caller."""
    if len(sources) != 1 or sources[0].kind != "document":
        raise AnalysisError("imessage_invalid_format")
    before = storage_identity(sources[0])
    if before is None:
        return prepare_import(sources, parameters), None, None
    publication = TemporaryFile()
    try:
        with gzip.GzipFile(fileobj=publication, mode="wb", compresslevel=1) as spool:
            publication_bytes = 0

            def retain_row(item):
                nonlocal publication_bytes
                row = {
                    "text": item["text"],
                    "values": item["values"],
                    "native_id_unique": item.get("native_id_unique"),
                }
                line = canonical_bytes(row) + b"\n"
                publication_bytes += len(line)
                if publication_bytes > MAX_PUBLICATION_BYTES:
                    raise AnalysisError("imessage_publication_limit")
                spool.write(line)

            data = prepare_import(sources, parameters, retain_ready_row=retain_row)
        if before != storage_identity(sources[0]):
            raise AnalysisError("imessage_source_changed")
        publication.seek(0)
        return data, publication, before
    except BaseException:
        publication.close()
        raise


def _unpublished(data):
    expected = data.copy()
    expected.pop("import_publication_version", None)
    metrics = expected["metrics"] = data["metrics"].copy()
    for field in ("created_rows", "reused_rows", "linked_rows"):
        metrics.pop(field, None)
    if "omitted_image_only_rows" in metrics:
        omitted = metrics.pop("omitted_image_only_rows")
        metrics["unresolved_rows"] -= omitted
        metrics["ready_rows"] += omitted
        metrics["unavailable_attachments"] -= metrics.pop("missing_local_attachments")
        expected["outcome"] = (
            "partial"
            if metrics["unresolved_rows"] or metrics["unavailable_attachments"]
            else "complete"
        )
        expected["imessage"] = data["imessage"].copy()
        expected["imessage"].pop("missing_image_paths", None)
        expected["imessage"].pop("retained_archived_rows", None)
    return expected


def _publication_batches(rows):
    batch, characters = [], 0
    for item in rows:
        values = item["values"]
        if "import_message" not in values:
            continue
        size = values["source_end"] - values["source_start"]
        if batch and (len(batch) >= BATCH_SIZE or characters + size > BATCH_CHARS):
            yield batch
            batch, characters = [], 0
        batch.append(item)
        characters += size
    if batch:
        yield batch


def _create_people(case, people, contexts):
    for selected in people.values():
        if selected["create"] is None:
            continue
        identifier = UUID(selected["id"])
        existing = Person.objects.filter(pk=identifier).first()
        if existing is not None:
            if (
                existing.case_id != case.pk
                or not contexts.filter(
                    Q(message__sender_id=identifier)
                    | Q(message__recipient_id=identifier)
                ).exists()
            ):
                raise AnalysisError("imessage_conflict")
            continue
        person = Person(pk=identifier, case=case, **selected["create"])
        person.full_clean()
        person.save()


def _same_observation(context, proposed, fields):
    observed = imported_message_time(context)
    if observed is None or proposed.occurred_at is None:
        return False
    new_fields = fields["source_context"]["raw_fields"]
    prior_fields = context.source_context.get("raw_fields", {})
    service = fields["account_identifiers"]["service"]
    prior_service = context.account_identifiers.get("service", "")
    if context.parser_version == fields["parser_version"]:
        return (
            observed == proposed.occurred_at
            and prior_service == service
            and prior_fields.get("Type", new_fields["Type"]) == new_fields["Type"]
        )
    if prior_fields.get("Type") != new_fields["Type"]:
        return False
    if prior_service and service and prior_service != service:
        return False
    tolerance = timedelta(seconds=2 if new_fields["Type"] == "Incoming" else 0)
    return abs(observed - proposed.occurred_at) <= tolerance


def _matching_messages(case, source, parser_version, pending):
    candidates = {
        native_id: (message, fields)
        for native_id, message, fields, _ in pending
        if native_id is not None
    }
    if not candidates:
        return {}
    versions = (
        IMESSAGE_FORMATS if parser_version in IMESSAGE_FORMATS else (parser_version,)
    )
    folded = {key for key in candidates if message_uuid_key(key, parser_version)}
    contexts = (
        CommunicationContext.objects.filter(
            case=case,
            source_document__case=case,
            source_sha256=F("source_document__sha256"),
            source_document__is_archived=False,
            native_id_unique=True,
            parser_version__in=versions,
            message__in=scoped_evidence(case, "text-message").filter(
                is_archived=False, recipient__isnull=False
            ),
        )
        .alias(folded_native_id=Lower("native_message_id"))
        .filter(
            Q(native_message_id__in=candidates.keys() - folded)
            | Q(folded_native_id__in=folded)
        )
        .exclude(source_document=source.item)
        .exclude(raw_timestamp="")
        .exclude(raw_timestamp__regex=DATE_ONLY_MESSAGE_PATTERN)
        .select_related("message")
        .order_by("folded_native_id", "message_id", "native_message_id")
        .iterator(chunk_size=32)
    )
    matches = {}
    for (native_id, message_id), observations in groupby(
        contexts,
        lambda context: (
            message_uuid_key(context.native_message_id, context.parser_version)
            or context.native_message_id,
            context.message_id,
        ),
    ):
        proposed, fields = candidates[native_id]
        for observation in observations:
            retained = observation.message
            if (
                str(retained.sender_id) != str(proposed.sender_id)
                or str(retained.recipient_id) != str(proposed.recipient_id)
                or retained.body != proposed.body
                or retained.occurred_at is None
                or abs(retained.occurred_at - proposed.occurred_at)
                > timedelta(seconds=2)
                or not _same_observation(observation, proposed, fields)
            ):
                break
        else:
            # A second qualifying message makes the match ambiguous.
            matches[native_id] = None if native_id in matches else message_id
    return matches


def _verify_retained_context(context, fields, *, include_media):
    if all(getattr(context, key) == value for key, value in fields.items()):
        return {}
    if not include_media:
        raise AnalysisError("imessage_conflict")

    # Older runs only recorded image occurrences. Verify their exact
    # interpretation and keep its immutable context and occurrence numbers.
    legacy, media = [], []
    for attachment in fields["attachments"]:
        if attachment["kind"] in message_html.MEDIA_SUFFIXES:
            media.append(attachment["part"])
        else:
            legacy.append(attachment)
    parts = {item["part"]: index for index, item in enumerate(legacy, start=1)}
    source_context = fields["source_context"]
    legacy_fields = fields | {
        "attachments": [item | {"part": parts[item["part"]]} for item in legacy],
        "source_context": source_context
        | {
            "parts": [
                part
                if "attachment" not in part
                else part | {"attachment": parts[part["attachment"]]}
                for part in source_context["parts"]
                if "attachment" not in part or part["attachment"] in parts
            ]
        },
    }
    if not media or any(
        getattr(context, key) != value for key, value in legacy_fields.items()
    ):
        raise AnalysisError("imessage_conflict")
    parts.update(
        (part, index) for index, part in enumerate(media, start=len(parts) + 1)
    )
    return parts


def _confirmed_preview(run, case, sources):
    if (
        run.operation != "imessage_import"
        or run.method_version != OPERATIONS["imessage_import"].version
        or run.parameters.get("phase") != "import"
    ):
        raise AnalysisError("imessage_invalid_confirmation")
    if (
        len(sources) != 1
        or sources[0].kind != "document"
        or sources[0].item.case_id != case.pk
    ):
        raise AnalysisError("source_unavailable")
    source = sources[0]
    if (
        len(run.inputs) != 1
        or run.inputs[0].get("evidence_id") != str(source.item.pk)
        or run.inputs[0].get("sha256") != source.item.sha256
    ):
        raise AnalysisError("imessage_source_changed")
    try:
        preview = AnalysisRun.objects.select_related("result").get(
            pk=confirmation_id(run.parameters.get("preview_run_id")),
            case=case,
            operation="imessage_import",
            method_version=OPERATIONS["imessage_import"].version,
            status__in=("complete", "partial"),
            result__case=case,
        )
    except AnalysisRun.DoesNotExist as error:
        raise AnalysisError("imessage_invalid_confirmation") from error
    if (
        preview.parameters.get("phase") != "preview"
        or len(preview.inputs) != 1
        or preview.inputs[0].get("evidence_id") != str(source.item.pk)
        or preview.inputs[0].get("sha256") != source.item.sha256
        or any(
            run.parameters.get(field) != preview.parameters.get(field)
            for field in ("timezone", "source_format", *DATE_BOUND_FIELDS)
        )
    ):
        raise AnalysisError("imessage_invalid_confirmation")
    return source, preview


def _verified_rows(run, sources, data, publication, source_marker):
    source = sources[0]
    # The normal worker stages one exact parse before taking the case lock.
    # Other storage backends without a file marker require full revalidation.
    if publication is not None and source_marker is not None:
        if storage_identity(source) != source_marker:
            raise AnalysisError("imessage_source_changed")
        expected = _unpublished(data)
        items = _staged_items(publication)
    else:
        expected = prepare_import(sources, run.parameters)
        if _unpublished(data) != expected:
            raise AnalysisError("imessage_invalid_confirmation")
        items = iter_import_rows(
            source,
            run.parameters
            | {
                "_imessage_interpretation_sha256": expected["imessage"][
                    "interpretation_sha256"
                ]
            },
        )
    return expected, items


def _additional_attachments(existing, item, group_source_id, attachments, recorded):
    """Reuse an unchanged observation and supply only truly missing attachments."""
    prepared = item["values"]["import_message"]
    message = existing.message
    if (
        message.body != item["text"]
        or str(message.sender_id) != prepared["sender_id"]
        or (str(message.recipient_id) if message.recipient_id else None)
        != prepared["recipient_id"]
        or message.group_source_id != group_source_id
        or imported_message_time(existing)
        != (
            parse_datetime(prepared["occurred_at"]) if prepared["occurred_at"] else None
        )
    ):
        raise AnalysisError("imessage_conflict")
    for attachment in attachments:
        previous = recorded.get(attachment.part)
        if previous is None:
            if message.is_archived:
                raise AnalysisError("imessage_conflict")
            attachment.context = existing
            yield attachment
        elif (previous.evidence_id, previous.kind, previous.path) != (
            attachment.evidence_id,
            attachment.kind,
            attachment.path,
        ):
            raise AnalysisError("imessage_conflict")


def _new_message(run, source, item, fields, parser_version, group_source_id):
    values = item["values"]
    prepared = values["import_message"]
    submission_prefix = (
        "whatsapp" if parser_version == WHATSAPP_PARSER_VERSION else "imessage"
    )
    submission_id = uuid5(source.item.pk, f"{submission_prefix}:{values['source_row']}")
    message = TextMessageEvidence(
        case_id=run.case_id,
        uploaded_by=run.requested_by,
        title=f"Imported message · row {values['source_row']}",
        body=item["text"],
        sender_id=prepared["sender_id"],
        recipient_id=prepared["recipient_id"],
        group_source_id=group_source_id,
        occurred_at=parse_datetime(prepared["occurred_at"])
        if prepared["occurred_at"] is not None
        else None,
        source=source.item.source,
        source_description=source_row_description(
            source.item.pk, values["source_row"], parser_version
        ),
        submission_id=submission_id,
        image_source_anchor=submission_id if not item["text"] else None,
    )
    message._prepare_original()
    key = None
    fields["native_id_unique"] = item.get("native_id_unique")
    if (
        fields["native_id_unique"]
        and message.body
        and message.occurred_at
        and not re.fullmatch(DATE_ONLY_MESSAGE_PATTERN, fields["raw_timestamp"])
    ):
        native_id = fields["native_message_id"]
        key = message_uuid_key(native_id, parser_version) or native_id
    return key, message


def _insert_batch(case, run, source, parser_version, pending, new_attachments):
    from core.case_search.indexing import add_sources

    linked = 0
    matches = _matching_messages(case, source, parser_version, pending)
    new_messages, new_contexts = [], []
    for key, message, fields, attachments in pending:
        match = matches.get(key)
        if match is None:
            new_messages.append(message)
        else:
            linked += 1
        context = CommunicationContext(
            case=case,
            message_id=match or message.pk,
            primary_message_id=None if match else message.pk,
            linked_existing=match is not None,
            source_document=source.item,
            import_run=run,
            **fields,
        )
        new_contexts.append(context)
        for attachment in attachments:
            attachment.context = context
            new_attachments.append(attachment)
    if new_messages:
        TextMessageEvidence.objects.bulk_create(new_messages, batch_size=BATCH_SIZE)
    if new_contexts:
        CommunicationContext.objects.bulk_create(new_contexts, batch_size=BATCH_SIZE)
    if new_attachments:
        MessageImageAttachment.objects.bulk_create(
            new_attachments, batch_size=BATCH_SIZE
        )
    if new_messages:
        add_sources(case.pk, "message", [message.pk for message in new_messages])
    return len(new_messages), linked


def apply_import(
    run, data, sources, *, publication=None, source_marker=None, originals=None
):
    """Publish bounded batches atomically; any failure rolls back the import."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Message publication requires a transaction.")
    if originals is None and run.parameters.get("source_format") == "html":
        raise RuntimeError("HTML publication requires rollback tracking for originals.")
    case = get_case(run.requested_by, run.case_id, edit=True, lock=True)
    source, preview = _confirmed_preview(run, case, sources)
    expected, items = _verified_rows(run, sources, data, publication, source_marker)
    summary = expected["imessage"]
    preview_summary = preview.result.data.get("imessage", {})
    roles = message_import_roles(summary)
    if (
        summary["interpretation_sha256"] != preview_summary.get("interpretation_sha256")
        or summary.get("is_group") != preview_summary.get("is_group")
        or roles != message_import_roles(preview_summary)
    ):
        raise AnalysisError("imessage_invalid_confirmation")
    people = confirmed_people(run.parameters, case, roles=roles)
    contexts = CommunicationContext.objects.filter(source_document=source.item)
    scope = Q(case=case, message__in=scoped_evidence(case, "text-message"))
    if contexts.exclude(scope).exists():
        raise AnalysisError("imessage_conflict")
    contexts = contexts.filter(scope)
    media = None
    if run.parameters.get("source_format") == "html":
        from phone.analysis.deterministic.message_images import ImagePublication

        media = ImagePublication(run, source, preview, summary, originals)
    people_checked = False
    group_source_id = source.item.pk if summary.get("is_group") else None
    parser_version = summary["parser_version"]
    created = reused = linked = 0
    for batch in _publication_batches(items):
        existing_rows = {
            context.source_row: context
            for context in contexts.filter(
                source_row__in=[item["values"]["source_row"] for item in batch]
            ).select_related("message")
        }
        pending = []
        new_attachments = []
        known_attachments = {}
        if media and existing_rows:
            for entry in MessageImageAttachment.objects.filter(
                context__in=existing_rows.values()
            ):
                known_attachments.setdefault(entry.context_id, {})[entry.part] = entry
        for item in batch:
            values = item["values"]
            fields = {name: values[name] for name in CONTEXT_FIELDS}
            existing = existing_rows.get(values["source_row"])
            recorded = known_attachments.get(existing.pk, {}) if existing else {}
            parts = (
                _verify_retained_context(
                    existing,
                    fields,
                    include_media=media is not None
                    and run.parameters.get("html_media") is True,
                )
                if existing
                else {}
            )
            attachments = media.occurrences(item, recorded, parts) if media else []
            if media and not item["text"] and not attachments:
                if existing is not None:
                    raise AnalysisError("imessage_conflict")
                media.omitted_messages += 1
                continue
            if not people_checked:
                _create_people(case, people, contexts)
                people_checked = True
            if existing is not None:
                new_attachments.extend(
                    _additional_attachments(
                        existing, item, group_source_id, attachments, recorded
                    )
                )
                reused += 1
                continue
            key, message = _new_message(
                run, source, item, fields, parser_version, group_source_id
            )
            pending.append((key, message, fields, attachments))
        added, matched = _insert_batch(
            case, run, source, parser_version, pending, new_attachments
        )
        created += added
        linked += matched
    if media:
        data.update(
            imessage=summary.copy(),
            metrics=expected["metrics"].copy(),
            outcome=expected["outcome"],
        )
        media.finish(data)
    data["import_publication_version"] = 2
    data["metrics"].update(created_rows=created, reused_rows=reused, linked_rows=linked)
    return created


def _staged_items(publication):
    with gzip.GzipFile(fileobj=publication, mode="rb") as spool:
        yield from map(json.loads, spool)
