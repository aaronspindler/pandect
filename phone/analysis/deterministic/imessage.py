"""Stream retained message exports through one bounded row interpreter."""

import csv
import hashlib
import io
import re
from datetime import date
from time import monotonic
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError
from core.analysis.sources import Source, output
from core.csv_import import (
    BoundedCSVRecords,
    BoundedCSVStream,
    CSVByteLimitExceeded,
    CSVRecordLimitExceeded,
)
from core.storage import (
    canonical_bytes,
    file_identity,
    local_source_path,
    open_private_file,
    private_file,
    storage_identity,
)
from people.models import Person
from phone.analysis.deterministic import message_html
from phone.message_csv import (
    HTML_PARSER_VERSION,
    IMESSAGE_PARSER_VERSION,
    WHATSAPP_PARSER_VERSION,
    import_file_limit,
    interpret_message_time,
    message_uuid_key,
)

PARSER_VERSION = IMESSAGE_PARSER_VERSION
DATE_BOUND_FIELDS = ("start_date", "end_date")
OUTSIDE_DATE_RANGE = "Message Date falls outside the selected date range."
SYSTEM_NOTIFICATION = "System notification with no participant attribution."
MISSING_GROUP_SENDER = "Incoming group message has no Sender ID."
MAX_FIELD_CHARS = 131072
MAX_SOURCE_ROWS = 250_000
MAX_READY_ROWS = 50_000
MAX_READY_TEXT_BYTES = 64 * 1024 * 1024
MAX_READY_ATTACHMENTS = 25_000
REVIEW_STEP_BYTES = 1024 * 1024
MAX_SENDER_NAMES = 5
MAX_GROUP_SENDERS = 100
HEADERS = (
    "Chat Session",
    "Message ID",
    "Message Date",
    "Delivered Date",
    "Read Date",
    "Edited Date",
    "Deleted Date",
    "Service",
    "Type",
    "Sender ID",
    "Sender Name",
    "Status",
    "Replying to",
    "Subject",
    "Text",
    "Reactions",
    "Attachment",
    "Attachment type",
)
WHATSAPP_HEADERS = (
    "Chat Session",
    "Message ID",
    "Message Date",
    "Sent Date",
    "Type",
    "Sender ID",
    "Sender Name",
    "Status",
    "Forwarded",
    "Replying to",
    "Text",
    "Reactions",
    "Attachment",
    "Attachment type",
    "Attachment info",
)
PARSER_BY_HEADERS = {
    frozenset(headers + extra): version
    for headers, version in (
        (HEADERS, PARSER_VERSION),
        (WHATSAPP_HEADERS, WHATSAPP_PARSER_VERSION),
    )
    for extra in ((), ("Quoted text",), ("Quoted text", "Previous text"))
}
# A valid CSV record can double each field character through quote escaping.
MAX_RECORD_CHARS = (
    max(len(headers) for headers in PARSER_BY_HEADERS) * (2 * MAX_FIELD_CHARS + 3) + 2
)
ROLES = ("account", "correspondent")
PERSON_FIELDS = {"first_name", "last_name", "phone_number", "email"}
CONTEXT_FIELDS = (
    "source_sha256",
    "source_row",
    "source_start",
    "source_end",
    "parser_version",
    "timezone",
    "raw_sender",
    "raw_recipient",
    "raw_timestamp",
    "native_message_id",
    "native_thread_id",
    "reply_to_id",
    "participants",
    "account_identifiers",
    "attachments",
    "source_context",
)
# Only authored review reasons may enter retained results or downloads.
ROW_REVIEW_REASONS = {
    message_html.AMBIGUOUS,
    message_html.LOCATION,
    message_html.MISSING_IMAGE,
    message_html.UNSUPPORTED,
    SYSTEM_NOTIFICATION,
    MISSING_GROUP_SENDER,
    "Unsupported message Type; choose Incoming or Outgoing.",
    "No message text; attachment references remain in the export.",
    "Message text exceeds the supported byte limit.",
    "A source identifier or timestamp exceeds 255 characters.",
    "Message Date is missing or invalid.",
    "Message Date is ambiguous or does not exist in this timezone.",
    "Message Date is required when limiting the import by date.",
    OUTSIDE_DATE_RANGE,
}


def confirmation_id(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise AnalysisError("imessage_invalid_confirmation") from error


def _zone(parameters):
    try:
        return ZoneInfo(parameters.get("timezone", ""))
    except (ZoneInfoNotFoundError, ValueError, TypeError) as error:
        raise AnalysisError("imessage_invalid_confirmation") from error


def _text_limit():
    return min(settings.PANDECT_MAX_TEXT_BYTES, 1024 * 1024)


def _sender_key(identifier):
    return "sender_" + hashlib.sha256(identifier.encode("utf-8")).hexdigest()


def message_import_roles(summary):
    """Return the exact person choices required by a prepared review."""
    if not summary.get("is_group"):
        return ROLES
    senders = tuple(sender["key"] for sender in summary["senders"])
    return ("account", *senders) if summary["requires_account"] else senders


def confirmed_people(parameters, case, *, roles=None):
    preview_id = confirmation_id(parameters.get("preview_run_id"))
    selections = parameters.get("people")
    if (
        not isinstance(selections, dict)
        or len(selections) > MAX_GROUP_SENDERS + 1
        or any(not isinstance(role, str) for role in selections)
        or (roles is not None and set(selections) != set(roles))
    ):
        raise AnalysisError("imessage_invalid_confirmation")
    people = {}
    for role, selected in selections.items():
        if not isinstance(selected, dict) or set(selected) != {"id", "create"}:
            raise AnalysisError("imessage_invalid_confirmation")
        identifier = confirmation_id(selected["id"])
        create = selected["create"]
        if create is None:
            if not Person.objects.filter(case=case, pk=identifier).exists():
                raise AnalysisError("imessage_invalid_confirmation")
        else:
            if (
                identifier != uuid5(preview_id, role)
                or not isinstance(create, dict)
                or set(create) - PERSON_FIELDS
                or any(not isinstance(value, str) for value in create.values())
            ):
                raise AnalysisError("imessage_invalid_confirmation")
            try:
                Person(pk=identifier, case=case, **create).full_clean(
                    validate_unique=False
                )
            except ValidationError as error:
                raise AnalysisError("imessage_invalid_confirmation") from error
        people[role] = {"id": str(identifier), "create": create}
    return people


def reply_rows(context, deadline):
    """Verify the entire CSV and keep only the reply and its explicit target."""
    export = context.source_document
    source = Source(str(export.pk), "document", export)
    reply = parent = None
    matches = 0
    target = context.reply_to_id
    for number, start, end, raw, version in _raw_rows(source, deadline=deadline):
        if version != context.parser_version:
            raise AnalysisError("source_changed")
        if number == context.source_row:
            reply = (number, start, end, raw)
        if raw["Message ID"] == target:
            matches += 1
            parent = (number, start, end, raw)
    return reply, parent, matches


def _raw_rows(
    source,
    *,
    source_format=None,
    include_media=False,
    review=None,
    checkpoint=None,
    deadline=None,
):
    """Yield logical records with their profile and verify file integrity at EOF."""
    if source.item.byte_size > import_file_limit():
        raise AnalysisError("imessage_import_limit")
    try:
        stream = (
            open_private_file(source.item, source.item.case_id, deadline=deadline)
            if deadline is not None
            else private_file(source.item, source.item.case_id).open("rb")
        )
        with stream as original:
            if source_format == "html":
                bounded = BoundedCSVStream(original, byte_limit=import_file_limit())
                with io.BufferedReader(bounded) as binary:
                    for row in message_html.html_rows(
                        binary,
                        headers=HEADERS,
                        byte_limit=import_file_limit(),
                        include_media=include_media,
                    ):
                        if row[0] > MAX_SOURCE_ROWS:
                            raise AnalysisError("imessage_source_row_limit")
                        yield (*row, HTML_PARSER_VERSION)
                if (
                    bounded.digest.hexdigest() != source.item.sha256
                    or bounded.size != source.item.byte_size
                ):
                    raise AnalysisError("imessage_source_changed")
                return
            path = local_source_path(source) if review is not None else None
            byte_offset = None
            offset, number = 0, 1
            if checkpoint:
                if file_identity(original, path) != review["source_marker"]:
                    raise AnalysisError("imessage_source_changed")
                byte_offset, offset, number, _, _ = checkpoint
                original.seek(byte_offset)
            elif review is not None:
                if (marker := file_identity(original, path)) is not None:
                    byte_offset = 3 if original.read(3) == b"\xef\xbb\xbf" else 0
                    original.seek(0)
                    review["source_marker"] = marker
            limit = import_file_limit() if deadline is None else source.item.byte_size
            bounded = BoundedCSVStream(original, byte_limit=limit)
            with io.TextIOWrapper(
                io.BufferedReader(bounded),
                encoding="utf-8" if checkpoint else "utf-8-sig",
                newline="",
            ) as text:
                records = BoundedCSVRecords(
                    text,
                    record_limit=MAX_RECORD_CHARS,
                    offset=offset,
                    byte_offset=byte_offset,
                )
                reader = iter(records)
                header = review["headers"] if checkpoint else next(reader, [])
                header_names = frozenset(header)
                parser_version = PARSER_BY_HEADERS.get(header_names)
                if parser_version is None or len(header) != len(header_names):
                    raise AnalysisError("imessage_invalid_format")
                if review is not None and byte_offset is not None:
                    review["headers"] = header
                while True:
                    if deadline is not None and monotonic() >= deadline:
                        raise AnalysisError("preview_busy")
                    start = records.offset
                    byte_start = records.byte_offset
                    cells = next(reader, None)
                    if cells is None:
                        break
                    if not cells:
                        continue
                    number += 1
                    if number - 1 > MAX_SOURCE_ROWS:
                        raise AnalysisError("imessage_source_row_limit")
                    if len(cells) != len(header) or any(
                        "\x00" in value for value in cells
                    ):
                        raise AnalysisError("imessage_invalid_format")
                    if any(len(value) > MAX_FIELD_CHARS for value in cells):
                        raise AnalysisError("imessage_import_limit")
                    if review is not None:
                        review["byte_start"] = byte_start
                    yield (
                        number,
                        start,
                        records.offset,
                        dict(zip(header, cells, strict=True)),
                        parser_version,
                    )
                if checkpoint:
                    return
                if number == 1:
                    raise AnalysisError("imessage_invalid_format")
                if (
                    bounded.digest.hexdigest() != source.item.sha256
                    or bounded.size != source.item.byte_size
                ):
                    raise AnalysisError("imessage_source_changed")
                if review and review.get("source_marker") != file_identity(
                    original, path
                ):
                    raise AnalysisError("imessage_source_changed")
    except (CSVByteLimitExceeded, CSVRecordLimitExceeded) as error:
        raise AnalysisError("imessage_import_limit") from error
    except csv.Error as error:
        code = (
            "imessage_import_limit"
            if str(error).startswith("field larger than field limit")
            else "imessage_invalid_format"
        )
        raise AnalysisError(code) from error
    except UnicodeDecodeError as error:
        raise AnalysisError("imessage_invalid_format") from error
    except (OSError, ValueError) as error:
        raise AnalysisError("source_unavailable") from error


def _check_date(event, zone, date_bounds):
    start_date, end_date = date_bounds
    if not (start_date or end_date):
        return
    if event is None:
        raise ValueError("Message Date is required when limiting the import by date.")
    export_date = event.astimezone(zone).date()
    if (start_date and export_date < start_date) or (
        end_date and export_date > end_date
    ):
        raise ValueError(OUTSIDE_DATE_RANGE)


def _row(
    source,
    number,
    start,
    end,
    raw,
    parser_version,
    zone,
    text_limit,
    people,
    date_bounds,
    *,
    is_group=False,
):
    direction = raw["Type"]
    sender_role = "account" if direction == "Outgoing" else "correspondent"
    recipient_role = "correspondent" if direction == "Outgoing" else "account"
    if is_group:
        recipient_role = ""
        if direction == "Incoming":
            identifier = raw["Sender ID"]
            sender_role = _sender_key(identifier) if identifier.strip() else ""
    system_notification = (
        parser_version == WHATSAPP_PARSER_VERSION and direction == "Notification"
    )
    raw_sender = raw["Sender ID"] or direction
    if system_notification:
        sender_role = recipient_role = ""
        raw_sender = raw["Sender ID"]
    attachment = {
        "href": raw["Attachment"],
        "type": raw["Attachment type"],
        "availability": "not ingested; source reference only",
    }
    if attachment_info := raw.get("Attachment info"):
        attachment["info"] = attachment_info
    values = {
        "source_document_id": str(source.item.pk),
        "source_sha256": source.item.sha256,
        "source_row": number,
        "source_start": start,
        "source_end": end,
        "parser_version": parser_version,
        "timezone": zone.key,
        "direction": direction,
        "sender_role": sender_role,
        "recipient_role": recipient_role,
        "raw_sender": raw_sender,
        "raw_recipient": "",
        "raw_timestamp": raw.get("HTML timestamp", raw["Message Date"]),
        "native_message_id": raw["Message ID"],
        "native_thread_id": "",
        "reply_to_id": raw["Replying to"],
        "participants": [],
        "account_identifiers": {
            "service": raw.get("Service", "WhatsApp"),
            "sender_id": raw["Sender ID"],
            "sender_name": raw["Sender Name"],
        },
        "attachments": [attachment]
        if attachment["href"] or attachment["type"] or attachment_info
        else [],
        "source_context": {
            "format": parser_version,
            "raw_fields": {
                name: value
                for name, value in raw.items()
                if name != "Text" and not name.startswith("HTML ")
            },
        },
    }
    is_html = parser_version == HTML_PARSER_VERSION
    if is_html:
        values["attachments"] = raw["HTML attachments"]
        values["source_context"]["parts"] = raw["HTML parts"]
        for label in (
            "HTML receipt",
            "HTML reply anchor",
            "HTML reply IDs",
            "HTML location event",
        ):
            if raw.get(label):
                values["source_context"]["raw_fields"][label] = raw[label]
    try:
        if is_html and raw["HTML reason"]:
            # Apply the investigator's selected dates to report-only entries too.
            if any(date_bounds):
                event = interpret_message_time(raw["Message Date"], zone)
                _check_date(event, zone, date_bounds)
            raise ValueError(raw["HTML reason"])
        if system_notification:
            raise ValueError(SYSTEM_NOTIFICATION)
        if direction not in {"Incoming", "Outgoing"}:
            raise ValueError("Unsupported message Type; choose Incoming or Outgoing.")
        if not raw["Text"] and not (
            is_html and any(a["path"] for a in values["attachments"])
        ):
            raise ValueError(
                "No message text; attachment references remain in the export."
            )
        if (
            len(raw["Text"]) > MAX_FIELD_CHARS
            or len(raw["Text"].encode("utf-8")) > text_limit
        ):
            raise ValueError("Message text exceeds the supported byte limit.")
        if any(
            len(values[name]) > 255
            for name in (
                "raw_sender",
                "raw_timestamp",
                "native_message_id",
                "reply_to_id",
            )
        ):
            raise ValueError("A source identifier or timestamp exceeds 255 characters.")
        event = interpret_message_time(raw["Message Date"], zone)
        occurred_at = event.isoformat() if event is not None else None
        values["occurred_at"] = occurred_at
        _check_date(event, zone, date_bounds)
        if is_group and direction == "Incoming" and not sender_role:
            raise ValueError(MISSING_GROUP_SENDER)
        if people is not None:
            if sender_role not in people:
                raise AnalysisError("imessage_invalid_confirmation")
            values["import_message"] = {
                "sender_id": people[sender_role]["id"],
                "recipient_id": None if is_group else people[recipient_role]["id"],
                "occurred_at": occurred_at,
            }
    except (ValueError, TypeError, OverflowError) as error:
        reason = str(error)
        values["unresolved_reason"] = (
            reason
            if reason in ROW_REVIEW_REASONS
            else "Message fields could not be interpreted; review the source row."
        )
    return {
        "label": ("Excluded message" if "unresolved_reason" in values else "Message")
        + f" row {number}",
        "text": raw["Text"],
        "source_ids": [str(source.id)],
        "anchors": [
            source.anchor(
                source_row=number,
                **(
                    {"html_start": start, "html_end": end}
                    if is_html
                    else {"csv_start": start, "csv_end": end}
                ),
            )
        ],
        "values": values,
    }


def _update_digest(digest, item):
    values = item["values"]
    digest.update(
        canonical_bytes(
            {
                "text": item["text"],
                "values": {
                    name: values.get(name)
                    for name in (
                        *CONTEXT_FIELDS,
                        "source_document_id",
                        "direction",
                        "sender_role",
                        "recipient_role",
                        "occurred_at",
                        "unresolved_reason",
                    )
                },
            }
        )
    )
    digest.update(b"\n")


def _date_scope(parameters):
    date_parameters = {
        field: parameters[field] for field in DATE_BOUND_FIELDS if field in parameters
    }
    try:
        start_date, end_date = date_bounds = tuple(
            date.fromisoformat(date_parameters[field])
            if field in date_parameters
            else None
            for field in DATE_BOUND_FIELDS
        )
    except (ValueError, TypeError) as error:
        raise AnalysisError("imessage_invalid_confirmation") from error
    if start_date and end_date and end_date < start_date:
        raise AnalysisError("imessage_invalid_confirmation")
    return date_parameters, date_bounds


def _message_id_digest(native_id, parser_version):
    key = message_uuid_key(native_id, parser_version) or native_id
    return hashlib.blake2b(key.encode(), digest_size=16).digest()


def _source_shape(source, *, check_repeats, source_format=None, include_media=False):
    """Classify verified source bytes before applying any row or date filters."""
    first_identifier = ""
    is_group = False
    seen, repeated = set(), set()
    for _, _, _, raw, parser_version in _raw_rows(
        source, source_format=source_format, include_media=include_media
    ):
        if not is_group and raw["Type"] == "Incoming":
            identifier = raw["Sender ID"]
            if identifier.strip():
                if first_identifier and first_identifier != identifier:
                    is_group = True
                    seen.clear()
                    repeated.clear()
                else:
                    first_identifier = identifier
        native_id = raw["Message ID"]
        if (
            check_repeats
            and not is_group
            and len(native_id) <= 255
            and native_id.strip()
        ):
            digest = _message_id_digest(native_id, parser_version)
            if digest in seen:
                repeated.add(digest)
            else:
                seen.add(digest)
    return is_group, repeated


def _stream_rows(source, parameters, state):
    zone = _zone(parameters)
    date_parameters, date_bounds = _date_scope(parameters)
    phase = parameters.get("phase", "preview")
    if phase not in ("preview", "import"):
        raise AnalysisError("imessage_invalid_confirmation")
    limit = (
        parameters.get("_imessage_text_limit_bytes", _text_limit())
        if phase == "preview"
        else _text_limit()
    )
    if type(limit) is not int or not 0 < limit <= 1024 * 1024:
        raise AnalysisError("imessage_invalid_confirmation")
    source_format = parameters.get("source_format")
    if source_format not in (None, "html"):
        raise AnalysisError("imessage_invalid_confirmation")
    is_html = source_format == "html"
    include_media = is_html and parameters.get("html_media") is True
    if (
        is_html
        and phase == "import"
        and not re.fullmatch(
            r"[0-9a-f]{64}", str(parameters.get("attachment_manifest_sha256", ""))
        )
    ):
        raise AnalysisError("imessage_invalid_confirmation")
    is_group, repeated_ids = _source_shape(
        source,
        check_repeats=phase == "import",
        source_format=source_format,
        include_media=include_media,
    )
    people = (
        confirmed_people(
            parameters, source.item.case, roles=None if is_group else ROLES
        )
        if phase == "import"
        else None
    )
    summary = {
        "chat_session": "",
        "sender_id": "",
        "sender_names": [],
        "sender_names_omitted": False,
        "sender_names_truncated": False,
        "chat_session_truncated": False,
        "sender_id_truncated": False,
        "source_document_id": str(source.item.pk),
        "source_sha256": source.item.sha256,
        "source_byte_size": source.item.byte_size,
        "timezone": zone.key,
        "text_limit_bytes": limit,
        "incoming_rows": 0,
        "outgoing_rows": 0,
    }
    metrics = {"source_rows": 0, "ready_rows": 0, "unresolved_rows": 0}
    if date_parameters:
        metrics["date_excluded_rows"] = 0
    digest = hashlib.sha256()
    session_label = ""
    sender_name_digests = []
    group_senders = {}
    requires_account = False
    review = state.get("review")
    checkpoints = []
    attachment_paths = {}
    path_bytes = ready_text_bytes = ready_attachments = 0
    if is_html:
        metrics["unavailable_attachments"] = 0
    for number, start, end, raw, parser_version in _raw_rows(
        source, source_format=source_format, include_media=include_media, review=review
    ):
        if (
            review
            and (byte_start := review["byte_start"]) is not None
            and (
                not checkpoints or byte_start - checkpoints[-1][0] >= REVIEW_STEP_BYTES
            )
        ):
            checkpoints.append(
                [
                    byte_start,
                    start,
                    number - 1,
                    metrics["source_rows"],
                    metrics["unresolved_rows"] + metrics.get("date_excluded_rows", 0),
                ]
            )
        if metrics["source_rows"] == 0:
            summary["parser_version"] = parser_version
            digest.update(
                canonical_bytes(
                    {
                        "parser_version": parser_version,
                        "timezone": zone.key,
                        "text_limit_bytes": limit,
                        **date_parameters,
                        **({"is_group": True} if is_group else {}),
                    }
                )
            )
        session = raw["Chat Session"]
        if session:
            if session_label and session_label != session:
                raise AnalysisError("imessage_multiple_chats")
            session_label = session
            summary["chat_session"] = session[:255]
            summary["chat_session_truncated"] = len(session) > 255
        if raw["Type"] == "Incoming":
            summary["incoming_rows"] += 1
            if not is_group:
                _add_direct_sender(summary, sender_name_digests, raw)
        elif raw["Type"] == "Outgoing":
            summary["outgoing_rows"] += 1
        item = _row(
            source,
            number,
            start,
            end,
            raw,
            parser_version,
            zone,
            limit,
            people,
            date_bounds,
            is_group=is_group,
        )
        metrics["source_rows"] += 1
        reason = item["values"].get("unresolved_reason")
        if is_html and reason != OUTSIDE_DATE_RANGE:
            for attachment in item["values"]["attachments"]:
                path = attachment["path"]
                if not path:
                    metrics["unavailable_attachments"] += 1
                elif not reason:
                    kind = attachment["kind"]
                    media_kind = kind if kind in message_html.MEDIA_SUFFIXES else None
                    if path not in attachment_paths:
                        attachment_paths[path] = media_kind
                        path_bytes += len(path.encode("utf-8"))
                        if len(attachment_paths) > 10000 or path_bytes > 512 * 1024:
                            raise AnalysisError("imessage_import_limit")
                    elif attachment_paths[path] != media_kind:
                        raise AnalysisError("imessage_conflict")
        if reason == OUTSIDE_DATE_RANGE:
            metrics["date_excluded_rows"] += 1
        elif reason:
            metrics["unresolved_rows"] += 1
        else:
            metrics["ready_rows"] += 1
            ready_text_bytes += len(item["text"].encode("utf-8"))
            ready_attachments += len(item["values"].get("attachments", ()))
            if (
                metrics["ready_rows"] > MAX_READY_ROWS
                or ready_text_bytes > MAX_READY_TEXT_BYTES
                or ready_attachments > MAX_READY_ATTACHMENTS
            ):
                raise AnalysisError("imessage_publication_limit")
            if is_group:
                role = item["values"]["sender_role"]
                if role == "account":
                    requires_account = True
                else:
                    _add_group_sender(group_senders, role, raw)
            elif people is not None:
                values = item["values"]
                native_id = values["native_message_id"]
                item["native_id_unique"] = bool(
                    native_id.strip()
                    and _message_id_digest(native_id, parser_version)
                    not in repeated_ids
                )
        _update_digest(digest, item)
        yield item
    if is_group:
        summary.update(
            is_group=True,
            senders=list(group_senders.values()),
            requires_account=requires_account,
        )
        if people is not None and set(people) != set(message_import_roles(summary)):
            raise AnalysisError("imessage_invalid_confirmation")
    if is_html:
        summary["image_paths"] = sorted(attachment_paths)
        media_paths = {path: kind for path, kind in attachment_paths.items() if kind}
        if media_paths:
            summary["media_paths"] = media_paths
    summary["interpretation_sha256"] = digest.hexdigest()
    expected = parameters.get("_imessage_interpretation_sha256")
    if expected is not None and expected != summary["interpretation_sha256"]:
        raise AnalysisError("imessage_invalid_confirmation")
    if checkpoints:
        summary["review"] = {
            key: review[key] for key in ("source_marker", "headers")
        } | {"checkpoints": checkpoints, "dates": date_parameters}
    state.update(imessage=summary, metrics=metrics)


def _add_direct_sender(summary, name_digests, raw):
    identifier = raw["Sender ID"]
    if identifier and (identifier.strip() or not summary["sender_id"]):
        summary["sender_id"] = identifier[:255]
        summary["sender_id_truncated"] = len(identifier) > 255
    name = raw["Sender Name"]
    name_digest = hashlib.sha256(name.encode("utf-8")).digest()
    if name and name_digest not in name_digests:
        if len(summary["sender_names"]) < MAX_SENDER_NAMES:
            summary["sender_names"].append(name[:255])
            name_digests.append(name_digest)
            summary["sender_names_truncated"] |= len(name) > 255
        else:
            summary["sender_names_omitted"] = True


def _add_group_sender(senders, role, raw):
    if role not in senders:
        if len(senders) >= MAX_GROUP_SENDERS:
            raise AnalysisError("imessage_sender_limit")
        senders[role] = {"key": role, "id": raw["Sender ID"], "names": []}
    names = senders[role]["names"]
    name = raw["Sender Name"][:255]
    if name and len(names) < MAX_SENDER_NAMES and name not in names:
        names.append(name)


def iter_import_rows(source, parameters):
    """Yield row items; exhaust to verify checksum, chat shape, and optional digest.

    Historical review may supply `_imessage_text_limit_bytes` and
    `_imessage_interpretation_sha256` from its retained compact summary. Import
    publication always uses the current operator text limit.
    """
    return _stream_rows(source, parameters, {})


def read_import_page(
    source, parameters, *, page, per_page=25, excluded_only=False, retained=None
):
    """Page verified rows, optionally showing only rows omitted by the review."""
    if (
        type(page) is not int
        or page < 1
        or type(per_page) is not int
        or not 1 <= per_page <= 100
    ):
        raise AnalysisError("imessage_invalid_confirmation")
    rows, samples = [], []
    start = (page - 1) * per_page
    if retained and (review := retained["imessage"].get("review")):
        summary = retained["imessage"]
        marker = review["source_marker"]
        dates, date_bounds = _date_scope(parameters)
        if (
            summary["source_sha256"] == source.item.sha256
            and summary["timezone"] == parameters["timezone"]
            and summary["text_limit_bytes"] == parameters["_imessage_text_limit_bytes"]
            and summary["interpretation_sha256"]
            == parameters["_imessage_interpretation_sha256"]
            and dates == review["dates"]
            and storage_identity(source) == marker
        ):
            rank = 4 if excluded_only else 3
            checkpoint = next(
                item for item in reversed(review["checkpoints"]) if item[rank] <= start
            )
            total = checkpoint[rank]
            stream = _raw_rows(source, review=review.copy(), checkpoint=checkpoint)
            try:
                zone = _zone(parameters)
                for number, left, right, raw, parser in stream:
                    item = _row(
                        source,
                        number,
                        left,
                        right,
                        raw,
                        parser,
                        zone,
                        summary["text_limit_bytes"],
                        None,
                        date_bounds,
                        is_group=summary.get("is_group", False),
                    )
                    if excluded_only and not item["values"].get("unresolved_reason"):
                        continue
                    if total >= start:
                        rows.append(item)
                    total += 1
                    if len(rows) >= per_page:
                        break
            finally:
                stream.close()
            if storage_identity(source) != marker:
                raise AnalysisError("imessage_source_changed")
            metrics = retained["metrics"]
            total = metrics["source_rows"]
            if excluded_only:
                total = metrics["unresolved_rows"] + metrics.get(
                    "date_excluded_rows", 0
                )
            return rows, total, retained["imessage_samples"]
    total = 0
    for index, item in enumerate(iter_import_rows(source, parameters)):
        if index < 3:
            samples.append(_sample(item))
        if excluded_only and not item["values"].get("unresolved_reason"):
            continue
        if start <= total < start + per_page:
            rows.append(item)
        total += 1
    return rows, total, samples


def _sample(item):
    values = item["values"]
    return {
        "text": item["text"][:240],
        "values": {
            "source_row": values["source_row"],
            "direction": values["direction"][:255],
            "raw_timestamp": values["raw_timestamp"][:255],
            "unresolved_reason": values.get("unresolved_reason", ""),
        },
    }


def prepare_import(sources, parameters, *, retain_ready_row=None):
    """Retain a compact summary and digest; never store a per-row result payload."""
    sources = list(sources)
    if len(sources) != 1 or sources[0].kind != "document" or sources[0].attachment:
        raise AnalysisError("imessage_invalid_format")
    state = {}
    # Retained display overrides belong only to read_import_page/iter_import_rows.
    parameters = {
        key: value
        for key, value in parameters.items()
        if not key.startswith("_imessage_")
    }
    samples = []
    retain_samples = parameters.get("phase", "preview") == "preview"
    if retain_samples:
        state["review"] = {}
    for item in _stream_rows(sources[0], parameters, state):
        if retain_samples and len(samples) < 3:
            samples.append(_sample(item))
        if retain_ready_row is not None and "import_message" in item["values"]:
            retain_ready_row(item)
    unresolved = state["metrics"]["unresolved_rows"]
    chat_type = "group chat" if state["imessage"].get("is_group") else "direct chat"
    is_html = parameters.get("source_format") == "html"
    profile = "HTML" if is_html else "CSV"
    data = output(
        f"Prepared message {profile} rows for participant and timezone review."
        if parameters.get("phase", "preview") == "preview"
        else f"Prepared confirmed {profile} messages for atomic publication.",
        metrics=state["metrics"],
        warnings=[
            "Message text and attachment references come from the retained HTML."
            if is_html
            else "The original CSV remains the retained source. Text preserves the "
            "decoded CSV Text field; attachments are references and are never "
            "opened or fetched.",
            f"Confirm that this is one {chat_type}. Source labels do not verify "
            "identity or establish group membership. Edited/deleted markers do "
            "not recover earlier content.",
        ],
        outcome="partial"
        if unresolved or state["metrics"].get("unavailable_attachments")
        else "complete",
    )
    data["imessage"] = state["imessage"]
    if retain_samples:
        data["imessage_samples"] = samples
    return data
