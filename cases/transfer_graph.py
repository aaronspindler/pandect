"""Capture and restore one case without invoking evidence intake or workers."""

import hashlib
import json
import re
from collections import Counter, OrderedDict, defaultdict
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import batched, groupby
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection, models
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils.duration import duration_iso_string
from django.utils.functional import SimpleLazyObject
from django.utils.timezone import is_naive, now

from core.analysis.catalogue_policy_v1 import materialize_catalogue_visibility
from core.analysis.errors import AnalysisError
from core.analysis.report_index import measurements_v1, timing_values_v1
from core.analysis.result_validation import validate_output
from core.evidence.types import KINDS
from core.models import AnalysisFinding, AnalysisReportIndex, FileEvidence
from core.parser_contract import valid_region
from core.storage import case_storage_key
from phone.instagram_parser import (
    PARSER_VERSION,
    InstagramImportError,
    instagram_page_path,
)
from phone.models import CallHistoryRow, CallPersonLink
from socialmedia.sherlock_jobs import ACTIVE_SCAN_STATUSES, expired_scans

from .deletion import CASE_PATHS
from .transfer_archive import MAX_FILES, MAX_MANIFEST, MAX_RECORDS, TransferError
from .transfer_attribution import actor_records, export_actor, import_actors
from .transfer_graph_schema import FIELDS
from .transfer_large_archive import MAX_LARGE_RECORDS
from .transfer_large_records import DiskRecords

HASH = re.compile(r"[0-9a-f]{64}\Z")
EVIDENCE = frozenset(model._meta.label_lower for model in KINDS.values())
ACTOR = "accounts.user"
PAIR = "phone.conversationpairrevision"
DAILY = "phone.dailyconversationreport"
ARTIFACT = "core.analysisartifact"
SHERLOCK_SCAN = "socialmedia.sherlockscan"
MESSAGE_ATTACHMENT = "phone.messageimageattachment"
MESSAGE_GROUP = "phone.conversationmessagegroup"
MESSAGE_MEMBERSHIP = "phone.conversationmessagemembership"
MESSAGE_MEDIA_FIELDS = {"audio_id", "document_id"}
INSTAGRAM_SOURCE = "phone.instagramsource"
INSTAGRAM_THREAD = "phone.instagramthread"
TEXT_MESSAGE = "phone.textmessageevidence"
WRITTEN_ATTRIBUTION = "text.writtenattribution"
FILE_NAMESPACE = UUID("6e94f32d-b46e-4c56-b38c-dc4563c6beb0")
CALL_EVIDENCE = {"phone.phonecallevidence", "phone.facetimeevidence"}
BATCH = 500
RELATED_RECORD_CACHE_BYTES = 2 * MAX_MANIFEST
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

OMISSIONS = (
    SHERLOCK_SCAN,
    "core.caseanalysisbatch",
    "core.analysisrun",
    "core.chatturn",
    "core.chatanalysisproposal",
    "phone.callhistoryimport",
    "phone.conversationgrouping",
    "phone.screenshotimportreview",
    "phone.messageimportfile",
    "phone.instagramstagedfile",
    "phone.dailyconversationreport",
    "geo.vehiclelocationimport",
    "geo.vehicletripgeneration",
)

# Only detach links to unfinished work. Everything else must resolve within the case.
OPTIONAL_WORK = {
    "core.analysisrun": ("previous_run_id",),
    "core.chatanalysisproposal": ("continuation_id",),
    "geo.vehicletripgeneration": ("previous_generation_id",),
    "geo.vehicletripstate": ("current_generation_id",),
}


class GraphError(ValueError):
    """A case graph cannot be transferred safely."""


def _model(label):
    return apps.get_model(label)


def _fields(label):
    model = _model(label)
    by_name = {field.attname: field for field in model._meta.concrete_fields}
    return [by_name[name] for name in FIELDS[label].split()]


def _scope(label, case_id):
    query = _model(label)._base_manager.all()
    path = CASE_PATHS.get(label, ("case_id",))[0]
    return query.filter(**{path: case_id})


def _retained(label, case_id, *, as_of=None):
    query = _scope(label, case_id)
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
        runs = _scope("core.analysisrun", case_id).exclude(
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


def _summary(records, files):
    counts = Counter()
    for label in EVIDENCE:
        for row in records.get(label, ()):
            counts[
                "archived_evidence" if row["is_archived"] else "active_evidence"
            ] += 1
    return dict(counts) | {
        "active_evidence": counts["active_evidence"],
        "archived_evidence": counts["archived_evidence"],
        "people": len(records.get("people.person", ())),
        "vehicles": len(records.get("vehicle.vehicle", ())),
        "findings": len(records.get("core.analysisfinding", ())),
        "notes": len(records.get("core.importantnote", ())),
        "chats": len(records.get("core.evidencechat", ())),
        "records": sum(map(len, records.values())),
        "files": len(files),
    }


def inventory(case):
    """Estimate counts without reading case content or opening originals."""
    summary = Counter()
    for model in KINDS.values():
        query = _scope(model._meta.label_lower, case.pk)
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
        label: _scope(label, case_id).count()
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


def _file_id(label, record_id):
    return str(uuid5(FILE_NAMESPACE, f"{label}:{record_id}"))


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
    identifier = _file_id(label, row.pk)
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


def _historical_execution(value):
    """Keep reader-visible model provenance without a reusable provider route."""
    if type(value) is not dict:
        raise GraphError("Invalid saved execution in case package.")
    return {
        key: value[key]
        for key in ("backend", "location", "model", "provider", "purpose", "effort")
        if key in value and isinstance(value[key], str)
    }


def _historical_fields(label, row):
    if label == "core.analysisrun":
        parameters = row["parameters"].copy()
        parameters.pop("_external_approval", None)
        if "_execution" in parameters:
            parameters["_execution"] = _historical_execution(parameters["_execution"])
        row["parameters"] = parameters
    elif label == "core.analysisresult":
        provenance = row["provenance"].copy()
        provenance.pop("external_approval", None)
        provenance.pop("external_services_revision", None)
        if "execution" in provenance:
            provenance["execution"] = _historical_execution(provenance["execution"])
        row["provenance"] = provenance
    elif label == "core.caseanalysisbatch":
        scope = row["scope"]
        row["scope"] = {
            key: value
            for key, value in scope.items()
            if key
            not in {
                "_cursor",
                "approval",
                "executions",
                "external_approvals",
                "external_grants",
                "search_revision",
                "token",
            }
        }
        if scope.get("type") == "message_leads":
            row["scope"].pop("execution", None)
            row["scope"].pop("grant", None)
    elif label == "core.chatturn":
        row["execution"] = _historical_execution(row["execution"])
        row["plan"] = {
            key: value
            for key, value in row["plan"].items()
            if key
            in {
                "timezone",
                "agent_version",
                "updated_from",
                "coverage",
                "cutoff_versions",
                "explicit_population_review",
                "filters",
                "history_digest",
                "history_sources_pinned",
                "history_turns",
                "literal",
                "recalled_sources",
                "recalled_turn",
                "review_kind",
                "review_version",
                "claim_support",
                "recorded_selection",
                "saved_extraction",
                "scoped_clarification",
            }
        }
    elif label == "geo.vehicletripgeneration" and row["geocode_status"] in {
        "pending",
        "queued",
        "running",
    }:
        row["geocode_status"] = "disabled"
        row["geocode_requested_by_id"] = None
    elif label == "core.chatanalysisproposal" and row["status"] == "approved":
        # Approved proposals with a completed linked result remain viewable. A
        # missing continuation or result must not resume the source authority.
        if row["continuation_id"] is None:
            row["status"] = "stopped"
    elif label == "phone.screenshotimportreview":
        row["state"] = {
            key: value
            for key, value in row["state"].items()
            if key in {"published", "people", "image_order", "published_revisions"}
        }
    return row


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
    for history in _model("accounts.historicalactor").objects.filter(case=case):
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
        fields = _fields(label)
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
            if label == TEXT_MESSAGE and row.voice_note_id is None:
                wire.pop("voice_note_id")
            if label == SHERLOCK_SCAN and row.status in ACTIVE_SCAN_STATUSES:
                # The retained selection includes active rows only after expiry.
                wire.update(
                    status="failed",
                    error_code="interrupted",
                    finished_at=_wire(row.expires_at),
                )
            record = _historical_fields(label, wire)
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
    graph = {
        "case_id": str(case.pk),
        "name": next(iter(records["cases.case"]))["name"],
        "summary": _summary(records, files),
        "omissions": _omissions(case.pk, as_of=as_of),
        "actors": sorted(actors.values(), key=lambda actor: actor["key"]),
        "records": records,
        "files": [
            {key: value for key, value in file.items() if key != "key"}
            for file in files
        ],
        "unavailable": [],
        "available_replies": _available_replies(case.pk),
    }
    graph["unavailable"] = _source_unavailable(graph)
    validate(graph)
    return graph, files


def _record_ids(records):
    if isinstance(records, DiskRecords):
        return {label: rows.ids() for label, rows in records.items()}
    return {label: {row["id"] for row in rows} for label, rows in records.items()}


def _remove_unfinished_links(case_id, records):
    available = _record_ids(records)

    def save(label, row):
        if isinstance(records, DiskRecords):
            records.replace(label, row)

    for label, names in OPTIONAL_WORK.items():
        for field in _fields(label):
            if field.attname not in names:
                continue
            target = field.related_model._meta.label_lower
            for row in records.get(label, ()):
                pk = row[field.attname]
                if pk is None or pk in available.get(target, ()):
                    continue
                if not _scope(target, case_id).filter(pk=pk).exists():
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
                not _scope("core.analysisrun", case_id)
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


def _uuid(value):
    if type(value) is not str or len(value) != 36:
        raise GraphError("Invalid record identity in case package.")
    try:
        identifier = UUID(value)
    except ValueError:
        raise GraphError("Invalid record identity in case package.") from None
    if str(identifier) != value:
        raise GraphError("Invalid record identity in case package.")
    return identifier


def _data(value, depth=0):
    if depth > 45:
        raise GraphError("A case record exceeds the supported nesting limit.")
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise GraphError("Case records must have named fields.")
            _data(key, depth + 1)
            _data(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _data(item, depth + 1)
    elif isinstance(value, str):
        if "\x00" in value:
            raise GraphError("Case records contain unsupported text.")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise GraphError("Case records contain unsupported text.") from None
    elif type(value) is float:
        if not float("-inf") < value < float("inf"):
            raise GraphError("Case records contain an unsupported number.")
    elif value is not None and type(value) not in {int, bool}:
        raise GraphError("Case records contain an unsupported value.")


def _actor_index(actors):
    if type(actors) is not list or len(actors) > MAX_RECORDS:
        raise GraphError("Invalid historical actor list.")
    try:
        return actor_records(actors)
    except ValueError:
        raise GraphError("Invalid historical actor.") from None


def _file_index(files):
    if type(files) is not list:
        raise GraphError("Invalid file inventory.")
    if len(files) > MAX_FILES:
        raise TransferError("file_limit")
    index = {}
    for file in files:
        if type(file) is not dict or set(file) != {"id", "sha256", "size", "model"}:
            raise GraphError("Invalid file inventory.")
        identifier = file["id"]
        _uuid(identifier)
        if (
            identifier in index
            or type(file["size"]) is not int
            or not 0 < file["size"] <= 1024**3
            or type(file["sha256"]) is not str
            or HASH.fullmatch(file["sha256"]) is None
            or type(file["model"]) is not str
        ):
            raise GraphError("Invalid file inventory.")
        index[identifier] = file
    return index


def _field_value(field, value, actors):
    if value is None:
        if field.null:
            return None
        raise GraphError("A required field is missing from the case package.")
    if isinstance(field, models.ForeignKey):
        identifier = _uuid(value)
        if field.related_model._meta.label_lower == ACTOR and value not in actors:
            raise GraphError("The case package has an unknown historical actor.")
        return identifier
    if isinstance(field, models.UUIDField):
        return _uuid(value)
    if isinstance(field, models.JSONField):
        default = field.default
        if default in (dict, list) and type(value) is not default:
            raise GraphError("Invalid structure in a retained case record.")
        return value
    if isinstance(field, models.BooleanField) and type(value) is not bool:
        raise GraphError("Invalid field value in case package.")
    if isinstance(field, models.IntegerField) and type(value) is not int:
        raise GraphError("Invalid field value in case package.")
    if (
        isinstance(
            field,
            models.CharField
            | models.TextField
            | models.DateField
            | models.DurationField
            | models.DecimalField
            | models.FileField,
        )
        and type(value) is not str
    ):
        raise GraphError("Invalid field value in case package.")
    try:
        converted = field.to_python(value)
        field.run_validators(converted)
    except ValidationError, TypeError, ValueError, ArithmeticError:
        raise GraphError("Invalid field value in case package.") from None
    if isinstance(converted, datetime) and is_naive(converted):
        raise GraphError("A timestamp has no time zone.")
    if field.choices and converted not in dict(field.flatchoices):
        if converted not in field.empty_values:
            raise GraphError("Unknown status or choice in case package.")
    return converted


class _DiskInstances:
    """Materialize one row at a time, with a small cache for related rows."""

    def __init__(self, records, actors):
        self.records = records
        self.actors = actors
        self.fields = {label: _fields(label) for label in FIELDS}
        self.cache = OrderedDict()
        self.cache_bytes = 0

    def build(self, label, record):
        item = _make_instance(label, self.fields[label], record, self.actors)
        for field in self.fields[label]:
            if isinstance(field, models.ForeignKey):
                target = field.related_model._meta.label_lower
                pk = getattr(item, field.attname)
                if target != ACTOR and pk is not None:
                    field.set_cached_value(
                        item,
                        SimpleLazyObject(
                            lambda target=target, pk=pk: self.lookup(target, pk)
                        ),
                    )
        return item

    def lookup(self, label, pk):
        identifier = str(pk)
        key = (label, identifier)
        if key in self.cache:
            self.cache.move_to_end(key)
            record, _size = self.cache[key]
        else:
            rows = self.records[label]
            record = rows.get(identifier)
            size = rows.encoded_size(identifier)
            while (
                len(self.cache) >= 128
                or self.cache_bytes + size > RELATED_RECORD_CACHE_BYTES
            ):
                _, (_, evicted_size) = self.cache.popitem(last=False)
                self.cache_bytes -= evicted_size
            # A resolved Django relation can retain another large row.
            self.cache[key] = (record, size)
            self.cache_bytes += size
        return self.build(label, record)

    def __getitem__(self, label):
        return _DiskModelRows(self, label)


class _DiskModelRows:
    def __init__(self, instances, label):
        self.instances = instances
        self.label = label
        self.rows = instances.records.get(label)

    def __contains__(self, pk):
        return self.rows is not None and str(pk) in self.rows.ids()

    def __getitem__(self, pk):
        return self.instances.lookup(self.label, pk)

    def values(self):
        for row in self.rows or ():
            yield self.instances.build(self.label, row)


def _make_instance(label, fields, record, actors):
    return _model(label)(
        **{
            field.attname: _field_value(field, record.get(field.attname), actors)
            for field in fields
        }
    )


def _instances(graph, actors, files):
    records = graph["records"]
    disk = isinstance(records, DiskRecords)
    if (
        (not disk and type(records) is not dict)
        or "cases.case" not in records
        or set(records) - FIELDS.keys()
        or any(
            (not disk and type(rows) is not list) or not rows
            for rows in records.values()
        )
    ):
        raise GraphError("Invalid case record inventory.")
    if sum(map(len, records.values())) > (MAX_LARGE_RECORDS if disk else MAX_RECORDS):
        raise TransferError("record_limit")

    instances = _DiskInstances(records, actors) if disk else {}
    record_ids = {label: rows.ids() for label, rows in records.items()} if disk else {}
    used_files = set()
    case_id = _uuid(graph["case_id"])
    case_rows = records["cases.case"]
    if len(case_rows) != 1:
        raise GraphError("The records do not match the case inventory.")
    case_row = next(iter(case_rows))
    if (
        type(case_row) is not dict
        or case_row.get("id") != graph["case_id"]
        or case_row.get("name") != graph["name"]
        or not graph["name"].strip()
    ):
        raise GraphError("The records do not match the case inventory.")
    for label in FIELDS:
        fields = _fields(label)
        names = {f.attname for f in fields}
        allowed_names = [names]
        if label == MESSAGE_ATTACHMENT:
            allowed_names.append(names - MESSAGE_MEDIA_FIELDS)
        elif label == TEXT_MESSAGE:
            allowed_names.append(names - {"voice_note_id"})
        relations = [
            (field.attname, field.related_model._meta.label_lower)
            for field in fields
            if isinstance(field, models.ForeignKey)
            and field.related_model._meta.label_lower != ACTOR
        ]
        rows = {}
        for record in records.get(label, ()):
            if type(record) is not dict or set(record) not in allowed_names:
                raise GraphError("Unexpected fields in a retained case record.")
            if disk:
                _data(record, depth=3)
                for name, target in relations:
                    if record.get(name) is not None and (
                        type(record[name]) is not str
                        or record[name] not in record_ids.get(target, ())
                    ):
                        raise GraphError(
                            "A case record has a missing or unrelated reference."
                        )
            item = _make_instance(label, fields, record, actors)
            if item.pk in rows:
                raise GraphError("Duplicate record in case package.")
            if hasattr(item, "case_id") and item.case_id != case_id:
                raise GraphError("A retained record links outside its case.")
            for field in fields:
                if not isinstance(field, models.FileField):
                    continue
                identifier = record[field.attname]
                if not identifier:
                    if label == "phone.callevidenceattachment":
                        continue
                    raise GraphError("An original is missing from the file inventory.")
                info = files.get(identifier)
                checksum = (
                    item.audio_sha256
                    if label == "phone.callevidenceattachment"
                    else item.sha256
                )
                if (
                    identifier != _file_id(label, item.pk)
                    or not info
                    or identifier in used_files
                    or info["model"] != item._meta.model_name
                    or info["sha256"] != checksum
                    or (label != ARTIFACT and item.byte_size != info["size"])
                ):
                    raise GraphError("A file does not match its retained record.")
                used_files.add(identifier)
            if not disk:
                rows[item.pk] = item
        if not disk:
            instances[label] = rows

    if used_files != files.keys():
        raise GraphError("The records do not match the case inventory.")
    if disk:
        return instances

    for label, rows in instances.items():
        for field in _fields(label):
            if not isinstance(field, models.ForeignKey):
                continue
            target = field.related_model._meta.label_lower
            if target == ACTOR:
                continue
            target_rows = instances.get(target, {})
            for item in rows.values():
                pk = getattr(item, field.attname)
                if pk is None:
                    continue
                parent = target_rows.get(pk)
                if parent is None:
                    raise GraphError(
                        "A case record has a missing or unrelated reference."
                    )
                field.set_cached_value(item, parent)
    return instances


def _validated(graph):
    if (
        type(graph) is not dict
        or set(graph)
        != {
            "case_id",
            "name",
            "summary",
            "omissions",
            "actors",
            "records",
            "files",
            "unavailable",
            "available_replies",
        }
        or type(graph["name"]) is not str
        or type(graph["summary"]) is not dict
        or type(graph["omissions"]) is not dict
    ):
        raise GraphError("Invalid case inventory.")
    disk = isinstance(graph["records"], DiskRecords)
    record_limit = MAX_LARGE_RECORDS if disk else MAX_RECORDS
    if any(
        key not in OMISSIONS or type(value) is not int or not 0 < value <= record_limit
        for key, value in graph["omissions"].items()
    ):
        raise GraphError("Invalid case inventory.")
    if disk:
        _data({key: value for key, value in graph.items() if key != "records"})
    else:
        _data(graph)
    actors = _actor_index(graph["actors"])
    files = _file_index(graph["files"])
    instances = _instances(graph, actors, files)
    expected_replies = graph["available_replies"]
    if (
        type(expected_replies) is not list
        or any(
            _uuid(value) not in instances["core.chatturn"] for value in expected_replies
        )
        or expected_replies != sorted(set(expected_replies))
    ):
        raise GraphError("Invalid saved reply inventory.")
    summary = _summary(graph["records"], graph["files"])
    if graph["summary"] != summary or any(
        type(value) is not int for value in graph["summary"].values()
    ):
        raise GraphError("The records do not match the case inventory.")
    missing = _missing_references(graph)
    if graph["unavailable"] != _reference_list(missing):
        raise GraphError("Case references do not match historical source availability.")
    records = graph["records"]
    review_keys = (
        records.validation_keys()
        if disk and "socialmedia.sherlockreview" in records
        else nullcontext({})
    )
    with review_keys as reviewed_results:
        _check_sherlock(instances, reviewed_results)
    relationship_keys = (
        records.validation_keys()
        if disk
        and not (
            CALL_EVIDENCE
            | {
                MESSAGE_GROUP,
                TEXT_MESSAGE,
                "phone.communicationcontext",
                INSTAGRAM_SOURCE,
            }
        ).isdisjoint(records)
        else nullcontext({})
    )
    with relationship_keys as relationships:
        _domain(instances, relationships)
    return instances


def validate(graph):
    """Verify the wire schema and relationships without trusting destination rows."""
    _validated(graph)
    return graph


def _run_sources(run):
    if not hasattr(run, "_transfer_sources"):
        run._transfer_sources = {item["id"]: item for item in run.inputs}
    return run._transfer_sources


def _call_party_key(row_id, role):
    return b"c" + row_id.bytes + role.encode("ascii")


def _group_source_key(message_id, document_id):
    return b"m" + message_id.bytes + document_id.bytes


def _check_message_matches(instances, relationships):
    for member in instances[MESSAGE_MEMBERSHIP].values():
        group, message = member.group, member.message
        is_anchor = message.pk == group.anchor_id
        is_export = b"export-message" + message.pk.bytes in relationships
        is_screenshot = b"screenshot-message" + message.pk.bytes in relationships
        if (
            message.case_id != group.case_id
            or message.sender_id != group.sender_id
            or message.recipient_id != group.recipient_id
            or (member.removed_at is None and member.removed_by_id is not None)
            or (is_anchor and (not member.is_anchor_copy or member.removed_at))
            or (member.is_anchor_copy and member.removed_at is not None)
            or (
                member.is_anchor_copy
                and not is_anchor
                and (
                    not is_export
                    or (group.anchor_id and message.sha256 != group.anchor.sha256)
                )
            )
            or (is_anchor and not (is_export or is_screenshot))
            or (not member.is_anchor_copy and not is_screenshot)
        ):
            raise GraphError("Invalid conversation match membership.")
        relationships.setdefault(b"matched-group" + group.pk.bytes, b"")
        if member.removed_at is None:
            key = b"active-match" + message.pk.bytes
            if key in relationships:
                raise GraphError("A message is active in more than one match.")
            relationships.setdefault(key, b"")
        if is_anchor:
            relationships.setdefault(b"match-anchor" + group.pk.bytes, b"")

    for group in instances[MESSAGE_GROUP].values():
        if (
            group.sender_id == group.recipient_id
            or group.sender.case_id != group.case_id
            or group.recipient.case_id != group.case_id
            or b"matched-group" + group.pk.bytes not in relationships
            or (
                group.anchor_id
                and b"match-anchor" + group.pk.bytes not in relationships
            )
        ):
            raise GraphError("Invalid conversation match anchor.")


def _domain(instances, relationships):
    for item in instances["cases.case"].values():
        if item.reporting_timezone:
            try:
                ZoneInfo(item.reporting_timezone)
            except ValueError, ZoneInfoNotFoundError:
                raise GraphError("Unknown conversation reporting time zone.") from None

    if any(
        pair.first_person_id > pair.second_person_id
        for pair in instances[PAIR].values()
    ):
        raise GraphError("A conversation pair is out of order.")

    # Accumulate source keys before checking the records that depend on them.
    _check_instagram_pages(instances, relationships)
    _check_export_contexts(instances, relationships)
    _check_originals(instances, relationships)
    _check_message_sources(instances, relationships)
    _check_vehicle_locations(instances)
    _check_saved_chats(instances)
    _check_saved_analysis(instances)


def _check_instagram_pages(instances, relationships):
    for source in instances[INSTAGRAM_SOURCE].values():
        try:
            path = instagram_page_path(source.path)
            source.clean()
        except InstagramImportError, ValidationError:
            raise GraphError("Invalid retained Instagram source page.") from None
        key = b"instagram-source" + source.document_id.bytes
        if (
            path.rsplit("/", 1)[-1] != f"message_{source.page_number}.json"
            or key in relationships
        ):
            raise GraphError("Invalid retained Instagram source page.")
        relationships[key] = b""
        relationships.setdefault(b"instagram-thread" + source.thread_id.bytes, b"")
    for thread in instances[INSTAGRAM_THREAD].values():
        if b"instagram-thread" + thread.pk.bytes not in relationships:
            raise GraphError("The Instagram conversation's source pages are missing.")


def _check_export_contexts(instances, relationships):
    has_message_matches = bool(instances[MESSAGE_GROUP])
    for item in instances["phone.communicationcontext"].values():
        if item.source_sha256 != item.source_document.sha256:
            raise GraphError(
                "Message provenance no longer matches the original export."
            )
        if item.parser_version == PARSER_VERSION and (
            b"instagram-source" + item.source_document_id.bytes not in relationships
            or not isinstance(item.source_context, dict)
            or item.source_context.get("json_pointer")
            != f"/messages/{item.source_row - 1}"
        ):
            raise GraphError("An Instagram message's exact source is missing.")
        relationships.setdefault(
            _group_source_key(item.message_id, item.source_document_id), b""
        )
        if has_message_matches:
            relationships.setdefault(b"export-message" + item.message_id.bytes, b"")


def _check_message_original(item, relationships):
    if (item.recipient_id is None) == (item.group_source_id is None):
        raise GraphError("A message has an invalid destination.")
    has_recording = item.voice_note_id is not None
    originals = (
        bool(item.body),
        item.image_source_anchor is not None,
        has_recording,
    )
    if sum(originals) != 1 or (has_recording and item.recipient_id is None):
        raise GraphError("A message has invalid original material.")
    if has_recording:
        key = b"v" + item.voice_note_id.bytes
        if key in relationships:
            raise GraphError("Voice notes use the same original recording.")
        relationships[key] = b""
    if (
        item.group_source_id
        and _group_source_key(item.pk, item.group_source_id) not in relationships
    ):
        raise GraphError("The group message's original source is missing.")


def _check_originals(instances, relationships):
    for label in EVIDENCE | {"phone.callevidenceattachment"}:
        for item in instances[label].values():
            if HASH.fullmatch(item.sha256) is None:
                raise GraphError("Invalid original SHA-256.")
            if isinstance(item, FileEvidence):
                continue
            if label == TEXT_MESSAGE:
                _check_message_original(item, relationships)
            if label in CALL_EVIDENCE:
                _check_call(item, relationships)
            if label == "phone.callevidenceattachment" and (
                (item.phone_call_id is None) == (item.facetime_id is None)
                or not (item.transcript or item.file)
                or item.call.sender_id is None
                or item.call.recipient_id is None
                or (
                    not item.file
                    and (item.original_filename or item.audio_sha256 or item.byte_size)
                )
            ):
                raise GraphError("A call addition has invalid original material.")
            if label == "text.textevidence" and not item.body:
                raise GraphError("A retained text original is empty.")
            if label.startswith("geo.") and (
                (item.latitude is None) != (item.longitude is None)
                or (item.latitude is None and not item.address.strip())
                or (item.latitude is not None and not -90 <= item.latitude <= 90)
                or (item.longitude is not None and not -180 <= item.longitude <= 180)
            ):
                raise GraphError("Invalid location original in case package.")
            content = (
                item.body.encode("utf-8")
                if label == "text.textevidence"
                else item.original_bytes()
            )
            if hashlib.sha256(content).hexdigest() != item.sha256:
                raise GraphError("A retained original no longer matches its checksum.")

    for row in instances[WRITTEN_ATTRIBUTION].values():
        _check_written_attribution(row, instances)

    for link in instances["phone.callpersonlink"].values():
        if (
            relationships.pop(_call_party_key(link.row_id, link.role), None)
            != link.person_id.bytes
        ):
            raise GraphError("A call party link does not match its retained call.")

    for row in instances["phone.callhistoryimport"].values():
        if row.status != "completed" or row.source_sha256 != row.document.sha256:
            raise GraphError("Call import provenance no longer matches the original.")


def _check_message_sources(instances, relationships):
    has_message_matches = bool(instances[MESSAGE_GROUP])
    for row in instances[MESSAGE_ATTACHMENT].values():
        try:
            row.clean()
        except ValidationError:
            raise GraphError("An imported message has an invalid attachment.") from None
    for row in instances["phone.screenshotmessagesource"].values():
        if row.source_sha256 != row.image.sha256 or not valid_region(row.region):
            raise GraphError("Screenshot provenance no longer matches the original.")
        if has_message_matches:
            relationships.setdefault(b"screenshot-region" + row.message_id.bytes, b"")
    for row in instances["phone.screenshotmessagecontext"].values():
        try:
            row.validate_provenance()
        except ValidationError:
            raise GraphError("A screenshot message has invalid provenance.") from None
        if row.time_source_id is not None:
            sources = instances[_typed_kind(row.time_source_kind)]
            if (
                row.time_source_id in sources
                and sources[row.time_source_id].sha256 != row.time_source_sha256
            ):
                raise GraphError("A screenshot sent-time source checksum differs.")
        if b"screenshot-region" + row.message_id.bytes in relationships:
            relationships.setdefault(b"screenshot-message" + row.message_id.bytes, b"")
    _check_message_matches(instances, relationships)
    for row in instances["phone.screenshotimportreview"].values():
        if (
            not row.state.get("published")
            or _historical_fields("phone.screenshotimportreview", {"state": row.state})[
                "state"
            ]
            != row.state
        ):
            raise GraphError("Invalid published screenshot decisions in case package.")


def _check_vehicle_locations(instances):
    for row in instances["geo.vehiclelocationimport"].values():
        if (
            row.status != "complete"
            or not row.completed_at
            or row.document.uploaded_by_id != row.uploaded_by_id
        ):
            raise GraphError("Invalid retained vehicle import.")
    for row in instances["geo.vehiclelocationgpslink"].values():
        observation = row.observation
        if (
            row.source_row < 2
            or not -1440 <= row.observation_time_offset_minutes <= 1440
            or row.observation_sha256 != observation.sha256
            or observation.latitude is not None
            or not observation.import_batch_id
            or row.document_id == observation.import_batch.document_id
        ):
            raise GraphError("Invalid retained miTrail GPS source link.")
        try:
            ZoneInfo(row.timezone)
        except ValueError, ZoneInfoNotFoundError:
            raise GraphError("Unknown miTrail GPS export time zone.") from None
    for row in instances["geo.vehicletripstate"].values():
        if row.current_generation_id and (
            row.current_generation.state_id != row.pk
            or row.current_generation.vehicle_id != row.vehicle_id
        ):
            raise GraphError("Invalid current vehicle trip generation.")
    for row in instances["geo.vehicletripgeneration"].values():
        if (
            row.vehicle_id != row.state.vehicle_id
            or row.status in {"queued", "running"}
            or row.geocode_status in {"queued", "running", "pending"}
        ):
            raise GraphError("Invalid retained trip generation.")
    for row in instances["geo.vehicletrip"].values():
        if row.vehicle_id != row.generation.vehicle_id:
            raise GraphError("A trip does not match its vehicle generation.")
    for row in instances["geo.vehicletripsource"].values():
        if row.trip.generation_id != row.input.generation_id:
            raise GraphError("A trip source does not match its vehicle generation.")


def _check_saved_chats(instances):
    for row in instances["core.chatmatch"].values():
        if row.turn_id != row.source.turn_id or row.end != row.start + len(row.quote):
            raise GraphError("Invalid saved chat match.")
    for row in instances["core.chatanalysisproposal"].values():
        if row.status == "offered" or (
            row.continuation_id and row.continuation.chat_id != row.parent.chat_id
        ):
            raise GraphError("A saved proposal has an invalid continuation.")
    for row in instances["core.chatturn"].values():
        _check_reply(row.answer)
        if (
            row.status in {"queued", "running"}
            or (row.review_of_id and row.review_of.chat_id != row.chat_id)
            or _historical_fields(
                "core.chatturn",
                {
                    "execution": row.execution,
                    "plan": row.plan,
                },
            )
            != {"execution": row.execution, "plan": row.plan}
        ):
            raise GraphError("Invalid saved chat state in case package.")


def _check_saved_analysis(instances):
    for row in instances["core.analysisrun"].values():
        if (
            row.status in {"queued", "running"}
            or _historical_fields(
                "core.analysisrun",
                {
                    "parameters": row.parameters,
                },
            )["parameters"]
            != row.parameters
        ):
            raise GraphError("Invalid saved analysis state in case package.")
    for row in instances["core.analysisresult"].values():
        if (
            _historical_fields("core.analysisresult", {"provenance": row.provenance})[
                "provenance"
            ]
            != row.provenance
        ):
            raise GraphError("Invalid saved analysis provenance in case package.")
        # Some historical results omitted an empty summary. The owning result
        # validator checks item shapes, source keys and bounded anchor types.
        lengths = dict.fromkeys(_run_sources(row.run), 2**31 - 1)
        try:
            validate_output({"summary": "", **row.data}, (), source_lengths=lengths)
        except AnalysisError, TypeError, KeyError:
            raise GraphError("Invalid saved analysis result in case package.") from None
    for row in instances["core.analysisfinding"].values():
        if row.item_index >= len(row.result.data.get("items", ())):
            raise GraphError("A saved finding is missing its result item.")
    for row in instances["core.analysisfindingsource"].values():
        finding = row.finding
        result = finding.result
        item = result.data["items"][finding.item_index]
        original = _run_sources(result.run).get(str(row.source_id))
        if (
            original is None
            or str(row.source_id) not in item.get("source_ids", ())
            or original["kind"] != row.kind
            or original.get("evidence_id", original["id"]) != str(row.evidence_id)
            or original.get("attachment_id")
            != (str(row.attachment_id) if row.attachment_id else None)
            or original.get("sha256") != row.source_sha256
        ):
            raise GraphError("A saved finding has contradictory source information.")
    for row in instances["core.caseanalysisbatch"].values():
        if (
            row.status == "queued"
            or _historical_fields("core.caseanalysisbatch", {"scope": row.scope})[
                "scope"
            ]
            != row.scope
        ):
            raise GraphError("Invalid saved analysis batch state in case package.")


def _check_written_attribution(row, instances):
    if (row.text_evidence_id is None) == (row.passage_id is None):
        raise GraphError("A written attribution needs one retained source.")
    if row.text_evidence_id is not None:
        version = row.text_evidence.sha256
        texts = [row.text_evidence.body]
    else:
        from text.analysis.written_communication import _email_body

        passage = row.passage
        if (
            passage.kind not in {"document", "image"}
            or passage.result.run.operation not in {"native_text", "ocr"}
            or passage.attachment_id is not None
        ):
            raise GraphError("A written attribution has an unsupported passage.")
        version = hashlib.sha256(passage.text.encode()).hexdigest()
        texts = [passage.text]
        originals = instances[_typed_kind(passage.kind)]
        if passage.evidence_id in originals:
            original = originals[passage.evidence_id]
            if original.sha256 != passage.evidence_sha256:
                raise GraphError("A written passage no longer matches its original.")
            if (
                passage.kind == "document"
                and passage.result.run.operation == "native_text"
                and original.original_filename.lower().endswith(".eml")
            ):
                texts = [_email_body(passage.text, {})[0]]
        elif (
            passage.kind == "document" and passage.result.run.operation == "native_text"
        ):
            # A historical extraction may have lost its original and its filename.
            texts.append(_email_body(passage.text, {})[0])
    if row.source_sha256 != version or not any(
        0 <= row.start < row.end <= len(body)
        and body[row.start : row.end].strip()
        and row.text_sha256
        == hashlib.sha256(body[row.start : row.end].encode()).hexdigest()
        for body in texts
    ):
        raise GraphError("A written attribution no longer matches its retained source.")


def _check_call(item, calls):
    if not item.import_row_id:
        if item.sender_id is None or item.recipient_id is None:
            raise GraphError("A call is missing a participant.")
        return
    row = item.import_row
    if (
        row.disposition != CallHistoryRow.Disposition.PUBLISHED
        or row.issue
        or row.kind != item.communication_kind
        or row.occurred_at is None
        or row.occurred_at != item.occurred_at
        or row.duration != item.duration
        or row.batch.source_sha256 != row.batch.document.sha256
    ):
        raise GraphError("A call does not match its source row.")
    if row.pk.bytes in calls:
        raise GraphError("More than one call references the same source row.")
    calls[row.pk.bytes] = b""
    for role in CallPersonLink.Role:
        person_id = getattr(item, f"{role}_id")
        if person_id is not None:
            calls[_call_party_key(row.pk, role)] = person_id.bytes


def _check_reply(answer):
    claims = answer.get("claims", [])
    if type(claims) is not list:
        raise GraphError("Invalid saved reply claims.")
    for claim in claims:
        if (
            type(claim) is not dict
            or type(claim.get("text")) is not str
            or type(claim.get("citations")) is not list
        ):
            raise GraphError("Invalid saved reply claim.")
        for citation in claim["citations"]:
            if (
                type(citation) is not dict
                or type(citation.get("key")) is not str
                or type(citation.get("quote")) is not str
                or type(citation.get("start")) is not int
                or type(citation.get("end")) is not int
                or not 0 <= citation["start"] <= citation["end"]
                or citation["end"] - citation["start"] != len(citation["quote"])
            ):
                raise GraphError("Invalid saved reply citation.")


def _check_sherlock(instances, reviewed_results):
    for scan in instances[SHERLOCK_SCAN].values():
        if scan.status not in {"complete", "failed"}:
            raise GraphError("A case package contains unfinished Sherlock work.")
    for candidate in instances["socialmedia.sherlockcandidate"].values():
        if candidate.social_account_id and (
            candidate.social_account.person_id != candidate.person_id
        ):
            raise GraphError("A Sherlock account is attached to a different person.")
    for review in instances["socialmedia.sherlockreview"].values():
        if (
            review.scan.status != "complete"
            or review.candidate.person_id != review.scan.person_id
        ):
            raise GraphError("A Sherlock review references a different profile.")
        reviewed_results.setdefault(
            review.scan_id.bytes + review.candidate_id.bytes, b""
        )
        if review.evidence_id:
            sources = instances[_typed_kind(review.evidence_kind)]
            if not HASH.fullmatch(review.evidence_sha256) or (
                review.evidence_id in sources
                and review.evidence_sha256 != sources[review.evidence_id].sha256
            ):
                raise GraphError("A Sherlock citation has an invalid source checksum.")
    for row in instances["socialmedia.sherlocksiteresult"].values():
        if row.scan.status != "complete" or (
            row.candidate_id
            and (
                row.candidate.person_id != row.scan.person_id
                or row.candidate.site != row.site
            )
        ):
            raise GraphError("A Sherlock result references a different profile.")
        if row.status == "found" and row.candidate_id:
            reviewed_results.pop(row.scan_id.bytes + row.candidate_id.bytes, None)
    if reviewed_results:
        raise GraphError("A Sherlock review has no matching scan result.")


def _available_replies(case_id):
    from core.evidence_chat.services import reply_available

    query = _scope("core.chatturn", case_id).filter(status="complete")
    query = query.select_related("case", "chat").order_by("pk")
    try:
        return [str(row.pk) for row in query.iterator() if reply_available(row)]
    except KeyError, ValueError, TypeError, AttributeError:
        raise GraphError("A saved reply could not be verified.") from None


def _typed_kind(kind):
    if type(kind) is not str or kind not in KINDS:
        raise GraphError("A case package contains an unsupported evidence reference.")
    return KINDS[kind]._meta.label_lower


def _written_references(source):
    writing = source["written"]
    if type(writing) is not dict or type(writing.get("explicit")) is not bool:
        raise GraphError("A saved written comparison has an invalid attribution.")
    kind = writing.get("kind")
    identifier = writing.get("source_id")
    _uuid(identifier)
    if kind == "text" and source["kind"] == "text":
        if identifier != source.get("evidence_id"):
            raise GraphError("A saved writing span points to a different original.")
    elif kind == "passage" and source["kind"] in {"document", "image"}:
        yield "core.extractedpassage", identifier
    else:
        raise GraphError("A saved written comparison has an unsupported source.")
    if writing.get("person_id") is not None:
        yield "people.person", writing["person_id"]
    if writing["explicit"]:
        yield WRITTEN_ATTRIBUTION, writing.get("attribution_id")


def _typed_references(rows):
    for label, kind_field, id_field in (
        ("core.analysisfindingsource", "kind", "evidence_id"),
        ("core.extractedpassage", "kind", "evidence_id"),
        ("core.chatselectionmember", "kind", "evidence_id"),
        ("core.importantitem", "evidence_kind", "evidence_id"),
        ("phone.screenshotmessagecontext", "time_source_kind", "time_source_id"),
        ("socialmedia.sherlockreview", "evidence_kind", "evidence_id"),
    ):
        for row in rows.get(label, ()):
            if row[id_field] is not None:
                yield _typed_kind(row[kind_field]), row[id_field]
    for label in ("core.analysisfindingsource", "core.extractedpassage"):
        for row in rows.get(label, ()):
            if row["attachment_id"]:
                yield "phone.callevidenceattachment", row["attachment_id"]
    for row in rows.get("core.chatsource", ()):
        locator = row["locator"]
        if type(locator) is dict and locator.get("surface") == "trip":
            if (
                row["evidence_kind"] != "possible-trip"
                or row["evidence_kind"] != locator.get("kind")
                or row["evidence_id"] != locator.get("pk")
            ):
                raise GraphError("A saved chat source does not match its trip locator.")
        elif row["evidence_id"] is not None:
            yield _typed_kind(row["evidence_kind"]), row["evidence_id"]
        if row["result_id"]:
            yield "core.analysisresult", row["result_id"]
        yield from _locator_references(locator)
    for row in rows.get("core.narrativerelationship", ()):
        yield from _locator_references(row["locator"])

    for row in rows.get("core.analysisrun", ()):
        parameters = row["parameters"]
        if preview := parameters.get("preview_run_id"):
            yield "core.analysisrun", preview
        if (
            row["operation"] == "imessage_import"
            and parameters.get("phase") == "import"
        ):
            people = parameters.get("people", {})
            if type(people) is not dict:
                raise GraphError("A saved import has invalid participant links.")
            for selection in people.values():
                if type(selection) is dict:
                    if set(selection) != {"id", "create"}:
                        raise GraphError(
                            "A saved import has invalid participant links."
                        )
                    selection = selection["id"]
                yield "people.person", selection
        source_keys = set()
        for source in row["inputs"]:
            if type(source) is not dict or not {"kind", "id"} <= source.keys():
                raise GraphError("A saved analysis has an invalid source.")
            key = source["id"]
            if type(key) is not str or not key or key in source_keys:
                raise GraphError("A saved analysis has an invalid source identity.")
            source_keys.add(key)
            yield _typed_kind(source["kind"]), source.get("evidence_id", key)
            for field, model in (
                ("attachment_id", "phone.callevidenceattachment"),
                ("result_id", "core.analysisresult"),
                ("review_id", "core.analysisreview"),
            ):
                if source.get(field):
                    yield model, source[field]
            if "written" in source:
                yield from _written_references(source)
            if "call_person_ids" in source:
                parties = source["call_person_ids"]
                if type(parties) is not list or len(parties) != 2:
                    raise GraphError("A saved analysis has invalid call participants.")
                for person in parties:
                    if person is not None:
                        yield "people.person", person

    for row in rows.get("core.savedselection", ()):
        for member in row["members"]:
            if type(member) is not dict or not member.get("kind"):
                raise GraphError("A saved selection has an invalid source.")
            yield (
                _typed_kind(member["kind"]),
                member.get("evidence_id", member.get("id")),
            )
            if member.get("attachment_id"):
                yield "phone.callevidenceattachment", member["attachment_id"]
    for row in rows.get("phone.dailyconversationreport", ()):
        for source in row["source_ids"]:
            yield "phone.textmessageevidence", source
    for row in rows.get("phone.conversationsessionmember", ()):
        if row["context_id_snapshot"]:
            yield "phone.communicationcontext", row["context_id_snapshot"]
        if row["parent_message_id"]:
            yield "phone.textmessageevidence", row["parent_message_id"]
    for row in rows.get("phone.screenshotmessagecontext", ()):
        # This UUID is the saved analysis run, independent of any queued task.
        yield "core.analysisrun", row["import_id"]
    for row in rows.get(PAIR, ()):
        yield "people.person", row["first_person_id"]
        yield "people.person", row["second_person_id"]
    for row in rows.get("core.chatturn", ()):
        for key, model in (
            ("saved_extraction", "core.analysisrun"),
            ("updated_from", "core.chatturn"),
            ("recalled_turn", "core.chatturn"),
            ("scoped_clarification", "core.chatturn"),
        ):
            if row["plan"].get(key):
                yield model, row["plan"][key]
        for key, model in (
            ("recalled_sources", "core.chatsource"),
            ("history_turns", "core.chatturn"),
        ):
            items = row["plan"].get(key, [])
            if type(items) is not list:
                raise GraphError("A saved reply has invalid history references.")
            for identifier in items:
                yield model, identifier


def _locator_references(locator):
    if type(locator) is not dict:
        raise GraphError("A saved source locator is invalid.")
    # A historical context row with no material can have no locator.
    if not locator:
        return
    surface = locator.get("surface")
    label = (
        {
            "attachment": "phone.callevidenceattachment",
            "report": "core.analysisresult",
            "finding": "core.analysisfinding",
            "passage": "core.extractedpassage",
            "trip": "geo.vehicletrip",
            "social": "socialmedia.socialaccount",
        }.get(surface)
        if type(surface) is str
        else None
    )
    if surface == "original":
        label = _typed_kind(locator.get("kind"))
    if surface == "record":
        kind = locator.get("kind")
        label = (
            {
                "person": "people.person",
                "vehicle": "vehicle.vehicle",
                "poi": "geo.pointofinterest",
            }.get(kind)
            if type(kind) is str
            else None
        )
    if not label or not locator.get("pk"):
        raise GraphError("A saved source locator has an unknown target.")
    yield label, locator["pk"]
    if locator.get("result_id"):
        yield "core.analysisresult", locator["result_id"]
    deps = locator.get("dependencies", [])
    if type(deps) is not list:
        raise GraphError("A saved source locator has invalid dependencies.")
    for dep in deps:
        if type(dep) is not dict or not {"id", "kind"} <= dep.keys():
            raise GraphError("A saved source locator has invalid dependencies.")
        yield _typed_kind(dep["kind"]), dep["id"]


def _missing_references(graph):
    rows = graph["records"]
    known = _record_ids(rows)
    missing = defaultdict(set)
    disk = isinstance(rows, DiskRecords)
    remaining_header = min(MAX_MANIFEST, rows.metadata_limit) if disk else None
    for label, identifier in _typed_references(rows):
        present = type(identifier) is str and identifier in known.get(label, ())
        if not disk or not present:
            _uuid(identifier)
        if present or identifier in missing[label]:
            continue
        if remaining_header is not None:
            # Each missing reference must fit in the bounded metadata header.
            remaining_header -= (
                len(label) + len(identifier) + len('{"id":"","model":""},')
            )
            if remaining_header < 0:
                raise TransferError("metadata_limit")
        missing[label].add(identifier)
    return missing


def _reference_list(missing):
    return [
        {"model": label, "id": identifier}
        for label in sorted(missing)
        for identifier in sorted(missing[label])
    ]


def _source_unavailable(graph):
    missing = _missing_references(graph)
    for label, pks in missing.items():
        for batch in batched(pks, BATCH, strict=False):
            query = _model(label)._base_manager.filter(pk__in=batch)
            local = _scope(label, graph["case_id"]).filter(pk__in=batch)
            if query.exclude(pk__in=local.values("pk")).exists():
                raise GraphError("A saved source points outside the source case.")
    return _reference_list(missing)


def validate_files(graph, open_file):
    """Validate profiles of opaque retained artifacts after archive byte checks."""
    import base64
    from io import BytesIO

    from PIL import Image, UnidentifiedImageError

    from core.analysis.artifacts import MAX_ARTIFACT_BYTES, decode_artifact

    records = graph["records"]
    artifacts = records.get(ARTIFACT, ())
    if not artifacts:
        return
    runs = records["core.analysisrun"]
    results = records["core.analysisresult"]
    if not isinstance(records, DiskRecords):
        runs = {row["id"]: row for row in runs}
        results = {row["id"]: row for row in results}

    for artifact in artifacts:
        run = runs.get(results.get(artifact["result_id"])["run_id"])
        source_ids = {item["id"] for item in run["inputs"]}
        with open_file(artifact["file"]) as handle:
            raw = handle.read(MAX_ARTIFACT_BYTES + 1)
        image = artifact["kind"] == "image_preview"
        try:
            if not raw or len(raw) > MAX_ARTIFACT_BYTES:
                raise ValueError
            decode_artifact(
                {
                    "kind": artifact["kind"],
                    "content_type": "image/jpeg" if image else "application/json",
                    "data_base64": base64.b64encode(raw),
                    "source_id": artifact["source_id"],
                    "width": artifact["width"],
                    "height": artifact["height"],
                    "metadata": artifact["metadata"],
                },
                source_ids,
            )
            if image:
                with Image.open(BytesIO(raw), formats=["JPEG"]) as preview:
                    if preview.size != (artifact["width"], artifact["height"]):
                        raise ValueError
                    preview.verify()
        except AnalysisError, OSError, UnidentifiedImageError, ValueError:
            raise GraphError("A retained analysis artifact is invalid.") from None


def _insert_batches(items, record_sizes):
    if record_sizes is None:
        yield from batched(items, BATCH, strict=False)
        return
    group = []
    size = 0
    for item in items:
        item_size = record_sizes.encoded_size(str(item.pk))
        if group and (len(group) == BATCH or size + item_size > 8 * 1024 * 1024):
            yield group
            group = []
            size = 0
        group.append(item)
        size += item_size
    if group:
        yield group


def _raw_insert(label, items, record_sizes=None):
    model = _model(label)
    query = model._base_manager.all()
    fields = model._meta.local_concrete_fields
    for batch in _insert_batches(items, record_sizes):
        # This calls the pinned Django INSERT builder with raw fields. In
        # particular, auto_now(_add) must not replace source capture times.
        query._insert(batch, fields, raw=True, using=connection.alias)


def _pair_receivers(instances, case):
    pair_ids = {}
    for source in instances[PAIR].values():
        pair, _created = _model(PAIR).objects.get_or_create(
            case=case,
            first_person_id=source.first_person_id,
            second_person_id=source.second_person_id,
        )
        pair_ids[source.pk] = pair.pk
    return pair_ids


def _publication_rows(label, instances, files, actor_ids, pair_ids):
    fields = _fields(label)
    file_fields = [
        field.attname for field in fields if isinstance(field, models.FileField)
    ]
    actor_fields = [
        field.attname
        for field in fields
        if isinstance(field, models.ForeignKey)
        and field.related_model._meta.label_lower == ACTOR
    ]
    for item in instances[label].values():
        for name in file_fields:
            descriptor = getattr(item, name)
            if descriptor:
                setattr(item, name, files[descriptor.name])
        for name in actor_fields:
            key = getattr(item, name)
            if key is not None:
                setattr(item, name, actor_ids[str(key)])
        if label == DAILY:
            item.pair_id = pair_ids[item.pair_id]
        yield item


def insert(graph, owner, name, files):
    """Insert one verified case in the caller's publication transaction."""
    if not connection.in_atomic_block:
        raise RuntimeError("Case transfer publication requires a transaction.")
    if type(name) is not str or not name.strip() or len(name) > 255:
        raise GraphError("Invalid destination case name.")
    _data(name)
    instances = _validated(graph)
    descriptors = _file_index(graph["files"])
    if (
        set(files) != descriptors.keys()
        or len(set(files.values())) != len(files)
        or any(
            not case_storage_key(
                key, UUID(graph["case_id"]), model_name=descriptors[pk]["model"]
            )
            for pk, key in files.items()
        )
    ):
        raise GraphError("The import has an invalid final file inventory.")
    for label, unavailable in groupby(
        graph["unavailable"], key=lambda row: row["model"]
    ):
        identifiers = (row["id"] for row in unavailable)
        for chunk in batched(identifiers, BATCH, strict=False):
            if _model(label)._base_manager.filter(pk__in=chunk).exists():
                raise GraphError(
                    "A historical source conflicts with this installation."
                )
    case = instances["cases.case"][UUID(graph["case_id"])]
    case.owner = owner
    case.name = name
    case.external_ai_enabled = False
    # Self-links and current-generation links can point to a later insert.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")
    _raw_insert("cases.case", [case])
    case._state.adding = False
    case._state.db = connection.alias
    actor_ids = import_actors(case, graph["actors"])
    graph_records = graph["records"]
    disk = isinstance(graph_records, DiskRecords)
    pair_ids = {}
    for label in FIELDS:
        if label in {"cases.case", PAIR}:
            continue
        if label == DAILY:
            pair_ids = _pair_receivers(instances, case)
        _raw_insert(
            label,
            _publication_rows(label, instances, files, actor_ids, pair_ids),
            graph_records.get(label) if disk else None,
        )
    if "core.analysisfinding" in graph_records:
        materialize_catalogue_visibility(AnalysisFinding.objects.filter(case=case))

    def report_indexes():
        for result in instances["core.analysisresult"].values():
            metrics = result.data.get("metrics")
            yield AnalysisReportIndex(
                result_id=result.pk,
                text=measurements_v1(result.run.operation, metrics),
                timing_values=timing_values_v1(result.run.operation, metrics),
            )

    for batch in batched(report_indexes(), BATCH, strict=False):
        AnalysisReportIndex.objects.bulk_create(batch)
    # Fallible checks run before the caller records a successful receipt.
    connection.check_constraints()
    if _available_replies(case.pk) != graph["available_replies"]:
        raise GraphError("A retained reply changed availability during import.")
    return case
