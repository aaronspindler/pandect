"""Streaming message CSV review and atomic, case-authorized publication."""

import csv
import gzip
import hashlib
import io
import json
import re
from datetime import date, timedelta
from itertools import groupby
from tempfile import TemporaryFile
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils.dateparse import parse_datetime

from cases.permissions import get_case
from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.csv_import import (
    BoundedCSVRecords,
    BoundedCSVStream,
    CSVByteLimitExceeded,
    CSVRecordLimitExceeded,
)
from core.evidence.queries import scoped_evidence
from core.evidence.source_clocks import DATE_ONLY_MESSAGE_PATTERN
from core.models import AnalysisRun
from core.storage import (
    canonical_bytes,
    file_identity,
    local_source_path,
    private_file,
    storage_identity,
)
from people.models import Person
from phone.analysis.deterministic import message_html
from phone.message_csv import (
    HTML_PARSER_VERSION,
    IMESSAGE_PARSER_VERSION,
    WHATSAPP_PARSER_VERSION,
    canonical_message_uuid,
    imported_message_time,
    interpret_message_time,
    source_row_description,
)
from phone.models import (
    CommunicationContext,
    MessageImageAttachment,
    TextMessageEvidence,
)

PARSER_VERSION = IMESSAGE_PARSER_VERSION
IMESSAGE_FORMATS = (IMESSAGE_PARSER_VERSION, HTML_PARSER_VERSION)
DATE_BOUND_FIELDS = ("start_date", "end_date")
OUTSIDE_DATE_RANGE = "Message Date falls outside the selected date range."
SYSTEM_NOTIFICATION = "System notification with no participant attribution."
MISSING_GROUP_SENDER = "Incoming group message has no Sender ID."
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_FIELD_CHARS = 131072
MAX_SOURCE_ROWS = 250_000
MAX_READY_ROWS = 50_000
MAX_READY_TEXT_BYTES = 64 * 1024 * 1024
MAX_READY_ATTACHMENTS = 25_000
MAX_PUBLICATION_BYTES = 192 * 1024 * 1024
REVIEW_STEP_BYTES = 1024 * 1024
BATCH_SIZE = 500
BATCH_CHARS = 2 * 1024 * 1024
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
    frozenset(HEADERS): PARSER_VERSION,
    frozenset(WHATSAPP_HEADERS): WHATSAPP_PARSER_VERSION,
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


def _identifier(value):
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


def import_file_limit():
    return min(settings.PANDECT_MAX_FILE_BYTES, MAX_FILE_BYTES)


def _sender_key(identifier):
    return "sender_" + hashlib.sha256(identifier.encode("utf-8")).hexdigest()


def message_import_roles(summary):
    """Return the exact person choices required by a prepared review."""
    if not summary.get("is_group"):
        return ROLES
    senders = tuple(sender["key"] for sender in summary["senders"])
    return ("account", *senders) if summary["requires_account"] else senders


def _people(parameters, case, *, roles=None):
    preview_id = _identifier(parameters.get("preview_run_id"))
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
        identifier = _identifier(selected["id"])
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


def _raw_rows(
    source, *, source_format=None, include_media=False, review=None, checkpoint=None
):
    """Yield logical records with their profile and verify file integrity at EOF."""
    if source.item.byte_size > import_file_limit():
        raise AnalysisError("imessage_import_limit")
    try:
        with private_file(source.item, source.item.case_id).open("rb") as original:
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
            bounded = BoundedCSVStream(original, byte_limit=import_file_limit())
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


def _message_uuid_key(native_id, parser_version):
    return (
        canonical_message_uuid(native_id)
        if parser_version in IMESSAGE_FORMATS
        else None
    )


def _message_id_digest(native_id, parser_version):
    key = _message_uuid_key(native_id, parser_version) or native_id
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
        _people(parameters, source.item.case, roles=None if is_group else ROLES)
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


def prepare_import(sources, parameters, *, publication=None):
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
    publication_bytes = 0
    for item in _stream_rows(sources[0], parameters, state):
        if retain_samples and len(samples) < 3:
            samples.append(_sample(item))
        if publication is not None and "import_message" in item["values"]:
            row = {
                "text": item["text"],
                "values": item["values"],
                "native_id_unique": item.get("native_id_unique"),
            }
            line = canonical_bytes(row) + b"\n"
            publication_bytes += len(line)
            if publication_bytes > MAX_PUBLICATION_BYTES:
                raise AnalysisError("imessage_publication_limit")
            publication.write(line)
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
            data = prepare_import(sources, parameters, publication=spool)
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
    folded = {key for key in candidates if _message_uuid_key(key, parser_version)}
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
            _message_uuid_key(context.native_message_id, context.parser_version)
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


def apply_import(
    run, data, sources, *, publication=None, source_marker=None, originals=None
):
    """Publish bounded batches atomically; any failure rolls back the import."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Message publication requires a transaction.")
    if originals is None and run.parameters.get("source_format") == "html":
        raise RuntimeError("HTML publication requires rollback tracking for originals.")
    case = get_case(run.requested_by, run.case_id, edit=True, lock=True)
    if (
        run.operation != "imessage_import"
        or run.method_version != "2"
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
            pk=_identifier(run.parameters.get("preview_run_id")),
            case=case,
            operation="imessage_import",
            method_version="2",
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
    summary = expected["imessage"]
    preview_summary = preview.result.data.get("imessage", {})
    roles = message_import_roles(summary)
    if (
        summary["interpretation_sha256"] != preview_summary.get("interpretation_sha256")
        or summary.get("is_group") != preview_summary.get("is_group")
        or roles != message_import_roles(preview_summary)
    ):
        raise AnalysisError("imessage_invalid_confirmation")
    people = _people(run.parameters, case, roles=roles)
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
    submission_prefix = (
        "whatsapp" if parser_version == WHATSAPP_PARSER_VERSION else "imessage"
    )
    from core.case_search.indexing import add_sources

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
            prepared = values["import_message"]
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
                message = existing.message
                if (
                    message.body != item["text"]
                    or str(message.sender_id) != prepared["sender_id"]
                    or (str(message.recipient_id) if message.recipient_id else None)
                    != prepared["recipient_id"]
                    or message.group_source_id != group_source_id
                    or imported_message_time(existing)
                    != (
                        parse_datetime(prepared["occurred_at"])
                        if prepared["occurred_at"]
                        else None
                    )
                ):
                    raise AnalysisError("imessage_conflict")
                for attachment in attachments:
                    previous = recorded.get(attachment.part)
                    if previous is None:
                        if message.is_archived:
                            raise AnalysisError("imessage_conflict")
                        attachment.context = existing
                        new_attachments.append(attachment)
                    elif (previous.evidence_id, previous.kind, previous.path) != (
                        attachment.evidence_id,
                        attachment.kind,
                        attachment.path,
                    ):
                        raise AnalysisError("imessage_conflict")
                reused += 1
                continue
            submission_id = uuid5(
                source.item.pk, f"{submission_prefix}:{values['source_row']}"
            )
            message = TextMessageEvidence(
                case=case,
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
                key = _message_uuid_key(native_id, parser_version) or native_id
            pending.append((key, message, fields, attachments))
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
            CommunicationContext.objects.bulk_create(
                new_contexts, batch_size=BATCH_SIZE
            )
        if new_attachments:
            MessageImageAttachment.objects.bulk_create(
                new_attachments, batch_size=BATCH_SIZE
            )
        if new_messages:
            add_sources(case.pk, "message", [message.pk for message in new_messages])
            created += len(new_messages)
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
