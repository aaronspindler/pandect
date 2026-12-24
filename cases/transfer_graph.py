"""Capture one case and its file inventory in a repeatable-read snapshot."""

import json
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from django.db import models
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils.duration import duration_iso_string
from django.utils.timezone import now

from core.evidence.types import KINDS
from core.storage import case_storage_key
from socialmedia.sherlock_jobs import ACTIVE_SCAN_STATUSES, expired_scans

from .transfer_archive import MAX_FILES, MAX_MANIFEST, MAX_RECORDS, TransferError
from .transfer_attribution import export_actor
from .transfer_graph_schema import FIELDS
from .transfer_large_archive import MAX_LARGE_RECORDS
from .transfer_large_records import DiskRecords
from .transfer_records import (
    ACTOR,
    ARTIFACT,
    BATCH,
    DAILY,
    INSTAGRAM_THREAD,
    MESSAGE_ATTACHMENT,
    MESSAGE_MEDIA_FIELDS,
    OMISSIONS,
    PAIR,
    SHERLOCK_SCAN,
    TEXT_MESSAGE,
    GraphError,
    available_replies,
    case_records,
    graph_file_id,
    graph_summary,
    historical_fields,
    record_fields,
    record_ids,
    record_model,
)
from .transfer_references import source_unavailable
from .transfer_validation import validate

LARGE_RECORD_ORDER = {
    "core.analysisfindingsource": ("finding__result__run_id", "finding_id", "pk"),
    "core.analysisfinding": ("result_id", "pk"),
    "core.analysisresult": ("run_id", "pk"),
}

# Retain published records and history. Working copies remain on the source.
FILTERS = {
    "geo.vehiclelocationimport": Q(completed_at__isnull=False),
    "geo.vehiclelocationimportrow": Q(batch__completed_at__isnull=False),
    "phone.callhistoryimport": Q(status="completed"),
    "phone.callhistoryrow": Q(batch__status="completed"),
    "phone.callpersonlink": Q(row__batch__status="completed"),
    "core.chatturn": ~Q(status__in=("running", "queued")),
    "core.chatsource": ~Q(turn__status__in=("running", "queued")),
    "core.chatmatch": ~Q(turn__status__in=("running", "queued")),
    "core.chatselectionmember": ~Q(turn__status__in=("running", "queued")),
    "core.chatanalysisproposal": (
        ~Q(parent__status__in=("running", "queued")) & ~Q(status="offered")
    ),
    "phone.conversationgrouping": Q(published_at__isnull=False),
    "phone.conversationgroupingrequest": Q(grouping__published_at__isnull=False),
    "phone.conversationsession": Q(grouping__published_at__isnull=False),
    "phone.conversationsessionmember": Q(session__grouping__published_at__isnull=False),
    "phone.screenshotimportreview": Q(state__has_key="published")
    & ~Q(state__published={}),
    "phone.dailyconversationreport": Q(
        status__in=("complete", "insufficient", "failed")
    ),
    "geo.vehicletripgeneration": ~Q(status__in=("running", "queued")),
    "geo.vehicletrip": ~Q(generation__status__in=("running", "queued")),
    "geo.vehicletripinput": ~Q(generation__status__in=("running", "queued")),
    "geo.vehicletripsource": ~Q(trip__generation__status__in=("running", "queued")),
}

RUN_RELATIONS = {
    "core.analysisrun": "pk",
    "core.analysisresult": "run_id",
    "core.analysisfinding": "result__run_id",
    "core.analysisfindingsource": "finding__result__run_id",
    "core.analysisreview": "result__run_id",
    "core.extractedpassage": "result__run_id",
    "core.analysisartifact": "result__run_id",
    "core.extractionreuse": "run_id",
    "core.narrativerelationship": "result__run_id",
    "phone.screenshotimportreview": "run_id",
}

# Only detach links to unfinished work. Everything else must resolve within the case.
OPTIONAL_WORK = {
    "core.analysisrun": ("previous_run_id",),
    "core.chatanalysisproposal": ("continuation_id",),
    "geo.vehicletripgeneration": ("previous_generation_id",),
    "geo.vehicletripstate": ("current_generation_id",),
}


def _retained(label, case_id, *, as_of=None):
    query = case_records(label, case_id)
    if label == INSTAGRAM_THREAD:
        return query.filter(sources__isnull=False).distinct()
    if label == PAIR:
        return query.filter(pk__in=_retained(DAILY, case_id).values("pair_id"))
    if label == SHERLOCK_SCAN:
        return query.filter(Q(status__in=("complete", "failed")) | expired_scans(as_of))
    if label == "core.caseanalysisbatch":
        return query.filter(
            ~Q(status="queued")
            | Q(pk__in=_retained("core.analysisrun", case_id).values("batch_id"))
            | Q(pk__in=_retained("core.extractionreuse", case_id).values("batch_id"))
            | Q(
                pk__in=_retained("phone.conversationgrouping", case_id).values(
                    "batch_id"
                )
            )
            | Q(
                pk__in=_retained("phone.conversationgroupingrequest", case_id).values(
                    "batch_id"
                )
            )
        )
    if label in RUN_RELATIONS:
        runs = case_records("core.analysisrun", case_id).exclude(
            status__in=("running", "queued")
        )
        published_from = (
            runs.filter(operation="imessage_import", parameters__phase="import")
            .annotate(preview=KeyTextTransform("preview_run_id", "parameters"))
            .values("preview")
        )
        runs = runs.annotate(wire_pk=Cast("pk", models.CharField())).filter(
            ~Q(operation="imessage_import", parameters__phase="preview")
            | Q(wire_pk__in=published_from)
        )
        if label == "core.analysisrun":
            return runs
        query = query.filter(**{f"{RUN_RELATIONS[label]}__in": runs.values("pk")})
    return query.filter(FILTERS[label]) if label in FILTERS else query


def inventory(case):
    """Estimate counts without reading case content or opening originals."""
    summary = Counter()
    for model in KINDS.values():
        query = case_records(model._meta.label_lower, case.pk)
        summary["archived_evidence"] += query.filter(is_archived=True).count()
        summary["active_evidence"] += query.filter(is_archived=False).count()
    for key, label in (
        ("people", "people.person"),
        ("vehicles", "vehicle.vehicle"),
        ("findings", "core.analysisfinding"),
        ("notes", "core.importantnote"),
        ("chats", "core.evidencechat"),
    ):
        summary[key] = _retained(label, case.pk).count()
    return dict(summary), _omissions(case.pk)


def _omissions(case_id, *, as_of=None):
    totals = {
        label: case_records(label, case_id).count()
        - (_retained(label, case_id, as_of=as_of).count() if label in FIELDS else 0)
        for label in OMISSIONS
    }
    return {label: count for label, count in totals.items() if count}


def _wire(value):
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, timedelta):
        return duration_iso_string(value)
    if isinstance(value, Decimal | UUID):
        return str(value)
    return value


def _capture_file(label, row, value, files):
    if not value:
        return ""
    if len(files) >= MAX_FILES:
        raise TransferError("file_limit")
    if not case_storage_key(value.name, row.case_id, model_name=row._meta.model_name):
        raise GraphError("An original file has an invalid case storage key.")
    checksum = (
        row.audio_sha256 if label == "phone.callevidenceattachment" else row.sha256
    )
    try:
        size = value.size if label == ARTIFACT else row.byte_size
    except OSError:
        raise GraphError("A retained file is missing.") from None
    identifier = graph_file_id(label, row.pk)
    files.append(
        {
            "id": identifier,
            "key": value.name,
            "sha256": checksum,
            "size": size,
            "model": row._meta.model_name,
        }
    )
    return identifier


def capture(case, *, records=None):
    """Capture retained metadata within the caller's repeatable-read snapshot."""
    as_of = now()
    actors = {}
    files = []
    disk_records = isinstance(records, DiskRecords)
    if records is None:
        records = {}
    max_records = MAX_LARGE_RECORDS if disk_records else MAX_RECORDS
    actor_keys = {}
    for history in record_model("accounts.historicalactor").objects.filter(case=case):
        key = str(history.source_key)
        actors[key] = {"key": key, "label": history.label}
        actor_keys[history.user_id] = key

    def actor_key(user):
        if user.pk not in actor_keys:
            actor = export_actor(user, case, reserved_keys=actors)
            if actor["key"] in actors:
                raise GraphError("Two historical actors share an identity.")
            actors[actor["key"]] = actor
            actor_keys[user.pk] = actor["key"]
        return actor_keys[user.pk]

    count = encoded_size = 0
    for label in FIELDS:
        fields = record_fields(label)
        actor_fields = [
            field.name
            for field in fields
            if field.is_relation and field.related_model._meta.label_lower == ACTOR
        ]
        ordering = LARGE_RECORD_ORDER.get(label, ("pk",)) if disk_records else ("pk",)
        query = _retained(label, case.pk, as_of=as_of).order_by(*ordering)
        if actor_fields:
            query = query.select_related(*actor_fields)
        rows = []
        wide = any(
            isinstance(field, models.JSONField | models.TextField) for field in fields
        )
        for row in query.iterator(chunk_size=4 if wide else BATCH):
            count += 1
            if count > max_records:
                raise TransferError("record_limit")
            wire = {}
            for field in fields:
                value = getattr(row, field.attname)
                if value is not None and field.name in actor_fields:
                    value = actor_key(getattr(row, field.name))
                if isinstance(field, models.FileField):
                    value = _capture_file(label, row, value, files)
                wire[field.attname] = _wire(value)
            if label == MESSAGE_ATTACHMENT and row.image_id is not None:
                # Keep the shipped image-only row shape readable by older versions.
                for name in MESSAGE_MEDIA_FIELDS:
                    if wire[name] is None:
                        wire.pop(name)
            if label == "core.savedselection" and not row.working_set:
                wire.pop("working_set")
            if label == TEXT_MESSAGE and row.voice_note_id is None:
                wire.pop("voice_note_id")
            if label == SHERLOCK_SCAN and row.status in ACTIVE_SCAN_STATUSES:
                # The retained selection includes active rows only after expiry.
                wire.update(
                    status="failed",
                    error_code="interrupted",
                    finished_at=_wire(row.expires_at),
                )
            record = historical_fields(label, wire)
            if disk_records:
                records.add(label, record)
                continue
            try:
                encoded_size += len(
                    json.dumps(
                        record,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )
            except ValueError, UnicodeError, RecursionError:
                raise GraphError("A retained record cannot be transferred.") from None
            if encoded_size > MAX_MANIFEST:
                raise TransferError("metadata_limit")
            rows.append(record)
        if rows:
            records[label] = rows

    if len(records.get("cases.case", ())) != 1:
        raise GraphError("The source case is unavailable.")

    _remove_unfinished_links(case.pk, records)
    count_annotations = []
    graph = {
        "case_id": str(case.pk),
        "name": next(iter(records["cases.case"]))["name"],
        "summary": graph_summary(records, files),
        "omissions": _omissions(case.pk, as_of=as_of),
        "actors": sorted(actors.values(), key=lambda actor: actor["key"]),
        "records": records,
        "files": [
            {key: value for key, value in file.items() if key != "key"}
            for file in files
        ],
        "unavailable": [],
        "available_replies": available_replies(
            case.pk, count_annotations=count_annotations
        ),
    }
    if count_annotations:
        graph["available_count_annotations"] = count_annotations
    graph["unavailable"] = source_unavailable(graph)
    validate(graph)
    return graph, files


def _remove_unfinished_links(case_id, records):
    available = record_ids(records)

    def save(label, row):
        if isinstance(records, DiskRecords):
            records.replace(label, row)

    for label, names in OPTIONAL_WORK.items():
        for field in record_fields(label):
            if field.attname not in names:
                continue
            target = field.related_model._meta.label_lower
            for row in records.get(label, ()):
                pk = row[field.attname]
                if pk is None or pk in available.get(target, ()):
                    continue
                if not case_records(target, case_id).filter(pk=pk).exists():
                    raise GraphError("A retained record links outside its case.")
                row[field.attname] = None
                save(label, row)

    for row in records.get("core.caseanalysisbatch", ()):
        if row["status"] == "queued":
            row["status"] = "failed"
            row["error_code"] = "transfer_source_work"
            save("core.caseanalysisbatch", row)
    proposals = records.get("core.chatanalysisproposal", ())
    for row in proposals:
        if row["run_id"] and row["run_id"] not in available.get("core.analysisrun", ()):
            if (
                not case_records("core.analysisrun", case_id)
                .filter(pk=row["run_id"])
                .exists()
            ):
                raise GraphError("A saved proposal links outside its case.")
            row["run_id"] = None
            row["status"] = "stopped"
        elif row["status"] == "approved" and row["continuation_id"] is None:
            row["status"] = "stopped"
        else:
            continue
        save("core.chatanalysisproposal", row)
