"""Capture and restore one case without invoking evidence intake or workers."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import batched
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection, models
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils.duration import duration_iso_string
from django.utils.timezone import is_naive

from core.analysis.errors import AnalysisError
from core.analysis.report_index import measurements_v1, timing_values_v1
from core.analysis.result_validation import validate_output
from core.evidence.types import KINDS
from core.models import AnalysisReportIndex, FileEvidence
from core.parser_contract import valid_region
from core.storage import case_storage_key

from .deletion import CASE_PATHS
from .transfer_archive import MAX_FILES, MAX_MANIFEST
from .transfer_attribution import actor_records, export_actor, import_actors
from .transfer_graph_schema import FIELDS

HASH = re.compile(r"[0-9a-f]{64}\Z")
EVIDENCE = frozenset(model._meta.label_lower for model in KINDS.values())
ACTOR = "accounts.user"
PAIR = "phone.conversationpairrevision"
DAILY = "phone.dailyconversationreport"
ARTIFACT = "core.analysisartifact"
FILE_NAMESPACE = UUID("6e94f32d-b46e-4c56-b38c-dc4563c6beb0")
MAX_RECORDS = 300_000
BATCH = 500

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
    "core.caseanalysisbatch",
    "core.analysisrun",
    "core.chatturn",
    "core.chatanalysisproposal",
    "phone.callhistoryimport",
    "phone.conversationgrouping",
    "phone.screenshotimportreview",
    "phone.messageimportfile",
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


def _retained(label, case_id):
    query = _scope(label, case_id)
    if label == PAIR:
        return query.filter(pk__in=_retained(DAILY, case_id).values("pair_id"))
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


def _omissions(case_id):
    totals = {
        label: _scope(label, case_id).count()
        - (_retained(label, case_id).count() if label in FIELDS else 0)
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
        raise GraphError("The case exceeds the supported transfer file limit.")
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


def capture(case):
    """Capture retained metadata within the caller's repeatable-read snapshot."""
    actors = {}
    files = []
    records = {}
    actor_keys = {}
    for history in _model("accounts.historicalactor").objects.filter(case=case):
        key = str(history.source_key)
        actors[key] = {"key": key, "label": history.label}
        actor_keys[history.user_id] = key

    def actor_key(user):
        if user.pk not in actor_keys:
            actor = export_actor(user, case)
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
        query = _retained(label, case.pk).select_related(*actor_fields).order_by("pk")
        rows = []
        wide = any(
            isinstance(field, models.JSONField | models.TextField) for field in fields
        )
        for row in query.iterator(chunk_size=4 if wide else BATCH):
            count += 1
            if count > MAX_RECORDS:
                raise GraphError(
                    "The case exceeds the supported transfer record limit."
                )
            wire = {}
            for field in fields:
                value = getattr(row, field.attname)
                if value is not None and field.name in actor_fields:
                    value = actor_key(getattr(row, field.name))
                if isinstance(field, models.FileField):
                    value = _capture_file(label, row, value, files)
                wire[field.attname] = _wire(value)
            record = _historical_fields(label, wire)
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
                raise GraphError("The case metadata exceeds the package limit.")
            rows.append(record)
        if rows:
            records[label] = rows

    if len(records.get("cases.case", ())) != 1:
        raise GraphError("The source case is unavailable.")

    _remove_unfinished_links(case.pk, records)
    graph = {
        "case_id": str(case.pk),
        "name": records["cases.case"][0]["name"],
        "summary": _summary(records, files),
        "omissions": _omissions(case.pk),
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


def _remove_unfinished_links(case_id, records):
    available = {label: {row["id"] for row in rows} for label, rows in records.items()}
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

    for row in records.get("core.caseanalysisbatch", ()):
        if row["status"] == "queued":
            row["status"] = "failed"
            row["error_code"] = "transfer_source_work"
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
        if row["status"] == "approved" and row["continuation_id"] is None:
            row["status"] = "stopped"


def _uuid(value):
    if type(value) is not str:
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
    if type(files) is not list or len(files) > MAX_FILES:
        raise GraphError("Invalid file inventory.")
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


def _instances(graph, actors, files):
    records = graph["records"]
    if (
        type(records) is not dict
        or "cases.case" not in records
        or set(records) - FIELDS.keys()
        or any(type(rows) is not list or not rows for rows in records.values())
        or sum(map(len, records.values())) > MAX_RECORDS
    ):
        raise GraphError("Invalid case record inventory.")

    instances = {}
    used_files = set()
    case_id = _uuid(graph["case_id"])
    for label in FIELDS:
        fields = _fields(label)
        names = {f.attname for f in fields}
        rows = {}
        for record in records.get(label, ()):
            if type(record) is not dict or set(record) != names:
                raise GraphError("Unexpected fields in a retained case record.")
            kwargs = {
                field.attname: _field_value(field, record[field.attname], actors)
                for field in fields
            }
            item = _model(label)(**kwargs)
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
            rows[item.pk] = item
        instances[label] = rows

    if (
        set(instances["cases.case"]) != {case_id}
        or instances["cases.case"][case_id].name != graph["name"]
        or not graph["name"].strip()
        or used_files != files.keys()
    ):
        raise GraphError("The records do not match the case inventory.")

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
        or any(
            key not in OMISSIONS
            or type(value) is not int
            or not 0 < value <= MAX_RECORDS
            for key, value in graph["omissions"].items()
        )
    ):
        raise GraphError("Invalid case inventory.")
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
    _domain(instances)
    return instances


def validate(graph):
    """Verify the wire schema and relationships without trusting destination rows."""
    _validated(graph)
    return graph


def _domain(instances):
    for item in instances["cases.case"].values():
        if item.reporting_timezone:
            try:
                ZoneInfo(item.reporting_timezone)
            except ValueError, ZoneInfoNotFoundError:
                raise GraphError("Unknown conversation reporting time zone.") from None

    group_records = {
        (item.message_id, item.source_document_id, item.source_sha256)
        for item in instances["phone.communicationcontext"].values()
    }
    for label in EVIDENCE | {"phone.callevidenceattachment"}:
        for item in instances[label].values():
            if HASH.fullmatch(item.sha256) is None:
                raise GraphError("Invalid original SHA-256.")
            if isinstance(item, FileEvidence):
                continue
            if label == "phone.textmessageevidence":
                if (item.recipient_id is None) == (item.group_source_id is None):
                    raise GraphError("A message has an invalid destination.")
                if (
                    item.group_source_id
                    and (item.pk, item.group_source_id, item.group_source.sha256)
                    not in group_records
                ):
                    raise GraphError("The group message's original source is missing.")
            if label in {"phone.phonecallevidence", "phone.facetimeevidence"}:
                _check_call(item)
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

    for row in instances["geo.vehiclelocationimport"].values():
        if (
            row.status != "complete"
            or not row.completed_at
            or row.document.uploaded_by_id != row.uploaded_by_id
        ):
            raise GraphError("Invalid retained vehicle import.")
    for row in instances["phone.communicationcontext"].values():
        if row.source_sha256 != row.source_document.sha256:
            raise GraphError(
                "Message provenance no longer matches the original export."
            )
    for row in instances["phone.screenshotmessagesource"].values():
        if row.source_sha256 != row.image.sha256 or not valid_region(row.region):
            raise GraphError("Screenshot provenance no longer matches the original.")
    for row in instances["phone.screenshotmessagecontext"].values():
        try:
            row.validate_provenance()
        except ValidationError:
            raise GraphError("A screenshot message has invalid provenance.") from None
    for row in instances["phone.callhistoryimport"].values():
        if row.status != "completed" or row.source_sha256 != row.document.sha256:
            raise GraphError("Call import provenance no longer matches the original.")
    for row in instances["core.chatmatch"].values():
        if row.turn_id != row.source.turn_id or row.end != row.start + len(row.quote):
            raise GraphError("Invalid saved chat match.")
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
    source_indexes = {
        run.pk: {item["id"]: item for item in run.inputs}
        for run in instances["core.analysisrun"].values()
    }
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
        lengths = dict.fromkeys(source_indexes[row.run_id], 2**31 - 1)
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
        original = source_indexes[result.run_id].get(str(row.source_id))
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
    for row in instances["phone.screenshotimportreview"].values():
        if (
            not row.state.get("published")
            or _historical_fields("phone.screenshotimportreview", {"state": row.state})[
                "state"
            ]
            != row.state
        ):
            raise GraphError("Invalid published screenshot decisions in case package.")


def _check_call(item):
    if not item.import_row_id:
        if item.sender_id is None or item.recipient_id is None:
            raise GraphError("A call is missing a participant.")
        return
    row = item.import_row
    if (
        row.kind != item.communication_kind
        or row.occurred_at != item.occurred_at
        or row.duration != item.duration
        or row.batch.source_sha256 != row.batch.document.sha256
    ):
        raise GraphError("A call does not match its source row.")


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


def _typed_references(rows):
    for label, kind_field, id_field in (
        ("core.analysisfindingsource", "kind", "evidence_id"),
        ("core.extractedpassage", "kind", "evidence_id"),
        ("core.chatselectionmember", "kind", "evidence_id"),
        ("core.importantitem", "evidence_kind", "evidence_id"),
        ("phone.screenshotmessagecontext", "time_source_kind", "time_source_id"),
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
            for person in people.values():
                yield "people.person", person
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
    known = {label: {item["id"] for item in items} for label, items in rows.items()}
    missing = defaultdict(set)
    for label, identifier in _typed_references(rows):
        _uuid(identifier)
        if identifier not in known.get(label, ()):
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
    runs = {row["id"]: row for row in records.get("core.analysisrun", ())}
    results = {row["id"]: row for row in records.get("core.analysisresult", ())}

    for artifact in records.get(ARTIFACT, ()):
        run = runs[results[artifact["result_id"]]["run_id"]]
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


def _raw_insert(label, items):
    model = _model(label)
    query = model._base_manager.all()
    fields = model._meta.local_concrete_fields
    for batch in batched(items, BATCH, strict=False):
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
    for report in instances[DAILY].values():
        report.pair_id = pair_ids[report.pair_id]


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
    for label, identifiers in _missing_references(graph).items():
        for chunk in batched(identifiers, BATCH, strict=False):
            if _model(label)._base_manager.filter(pk__in=chunk).exists():
                raise GraphError(
                    "A historical source conflicts with this installation."
                )
    case = instances["cases.case"][UUID(graph["case_id"])]
    case.owner = owner
    case.name = name
    # Self-links and current-generation links can point to a later insert.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")
    _raw_insert("cases.case", [case])
    case._state.adding = False
    case._state.db = connection.alias
    actor_ids = import_actors(case, graph["actors"])
    for label in FIELDS:
        if label in {"cases.case", PAIR}:
            continue
        if label == DAILY:
            _pair_receivers(instances, case)
        items = instances[label].values()
        for field in _fields(label):
            if isinstance(field, models.FileField):
                for item in items:
                    descriptor = getattr(item, field.attname)
                    if descriptor:
                        setattr(item, field.attname, files[descriptor.name])
            if (
                isinstance(field, models.ForeignKey)
                and field.related_model._meta.label_lower == ACTOR
            ):
                for item in items:
                    key = getattr(item, field.attname)
                    if key is not None:
                        setattr(item, field.attname, actor_ids[str(key)])
        _raw_insert(label, items)

    indexes = []
    for result in instances["core.analysisresult"].values():
        metrics = result.data.get("metrics")
        indexes.append(
            AnalysisReportIndex(
                result_id=result.pk,
                text=measurements_v1(result.run.operation, metrics),
                timing_values=timing_values_v1(result.run.operation, metrics),
            )
        )
    AnalysisReportIndex.objects.bulk_create(indexes, batch_size=BATCH)
    # Fallible checks run before the caller records a successful receipt.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    if _available_replies(case.pk) != graph["available_replies"]:
        raise GraphError("A retained reply changed availability during import.")
    return case
