"""Validate the portable schema, reconstruct relationships and verify artifacts."""

from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from hashlib import sha256
from time import monotonic
from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.functional import SimpleLazyObject
from django.utils.timezone import is_naive

from core.analysis.errors import AnalysisError
from core.storage import canonical_bytes

from .transfer_archive import MAX_FILES, MAX_MANIFEST, MAX_RECORDS, TransferError
from .transfer_attribution import actor_records
from .transfer_graph_schema import FIELDS
from .transfer_integrity import check_relationships, check_sherlock
from .transfer_large_archive import MAX_LARGE_RECORDS
from .transfer_large_records import DiskRecords
from .transfer_records import (
    ACTOR,
    ARTIFACT,
    CALL_EVIDENCE,
    HASH,
    INSTAGRAM_SOURCE,
    MESSAGE_ATTACHMENT,
    MESSAGE_GROUP,
    MESSAGE_MEDIA_FIELDS,
    OMISSIONS,
    TEXT_MESSAGE,
    GraphError,
    graph_file_id,
    graph_summary,
    record_fields,
    record_model,
    record_uuid,
)
from .transfer_references import missing_references, reference_list

RELATED_RECORD_CACHE_BYTES = 2 * MAX_MANIFEST
MAX_ORDER_REPLAY_FILES = 128
MAX_ORDER_REPLAY_BYTES = 256 * 1024**2
ORDER_REPLAY_SECONDS = 45


def validate_data(value, depth=0):
    if depth > 45:
        raise GraphError("A case record exceeds the supported nesting limit.")
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise GraphError("Case records must have named fields.")
            validate_data(key, depth + 1)
            validate_data(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            validate_data(item, depth + 1)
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


def file_index(files):
    if type(files) is not list:
        raise GraphError("Invalid file inventory.")
    if len(files) > MAX_FILES:
        raise TransferError("file_limit")
    index = {}
    for file in files:
        if type(file) is not dict or set(file) != {"id", "sha256", "size", "model"}:
            raise GraphError("Invalid file inventory.")
        identifier = file["id"]
        record_uuid(identifier)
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
        identifier = record_uuid(value)
        if field.related_model._meta.label_lower == ACTOR and value not in actors:
            raise GraphError("The case package has an unknown historical actor.")
        return identifier
    if isinstance(field, models.UUIDField):
        return record_uuid(value)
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
        self.fields = {label: record_fields(label) for label in FIELDS}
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
    if label == "core.savedselection" and "working_set" not in record:
        record = dict(record, working_set=False)
    return record_model(label)(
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
    case_id = record_uuid(graph["case_id"])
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
        fields = record_fields(label)
        names = {f.attname for f in fields}
        allowed_names = [names]
        if label == MESSAGE_ATTACHMENT:
            allowed_names.append(names - MESSAGE_MEDIA_FIELDS)
        elif label == "core.savedselection":
            allowed_names.append(names - {"working_set"})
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
                validate_data(record, depth=3)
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
                    identifier != graph_file_id(label, item.pk)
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
        for field in record_fields(label):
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


def validated_instances(graph):
    if (
        type(graph) is not dict
        or set(graph) - {"available_count_annotations"}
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
        validate_data({key: value for key, value in graph.items() if key != "records"})
    else:
        validate_data(graph)
    actors = _actor_index(graph["actors"])
    files = file_index(graph["files"])
    instances = _instances(graph, actors, files)
    expected_replies = graph["available_replies"]
    annotations = graph.get("available_count_annotations", [])
    for inventory in (expected_replies, annotations):
        if (
            type(inventory) is not list
            or any(
                record_uuid(value) not in instances["core.chatturn"]
                for value in inventory
            )
            or inventory != sorted(set(inventory))
        ):
            raise GraphError("Invalid saved reply inventory.")
    if not set(annotations).isdisjoint(expected_replies):
        raise GraphError("A saved count cannot also be restricted to annotations.")
    for value in annotations:
        turn = instances["core.chatturn"][record_uuid(value)]
        count = turn.plan.get("exact_count")
        if (
            turn.status != "complete"
            or type(count) is not dict
            or count.get("body_only") is not False
            or not turn.plan.get("count_revision")
        ):
            raise GraphError("Invalid saved count annotation inventory.")
    summary = graph_summary(graph["records"], graph["files"])
    if graph["summary"] != summary or any(
        type(value) is not int for value in graph["summary"].values()
    ):
        raise GraphError("The records do not match the case inventory.")
    missing = missing_references(graph)
    if graph["unavailable"] != reference_list(missing):
        raise GraphError("Case references do not match historical source availability.")
    records = graph["records"]
    review_keys = (
        records.validation_keys()
        if disk and "socialmedia.sherlockreview" in records
        else nullcontext({})
    )
    with review_keys as reviewed_results:
        check_sherlock(instances, reviewed_results)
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
        check_relationships(instances, relationships)
    return instances


def validate(graph):
    """Verify the wire schema and relationships without trusting destination rows."""
    validated_instances(graph)
    return graph


@dataclass
class _OrderReplays:
    """One import attempt. Keep only digests of verified extractions."""

    verified: dict[bytes, bytes] = dataclass_field(default_factory=dict)
    files: int = 0
    size: int = 0
    seconds: float = 0


def _check_order_report(run, result, documents, open_file, replays):
    """Rebuild the complete comparison, including competing or skipped pages."""
    from django.conf import settings

    from core.analysis.reprocessing import describe_reprocessing_selection
    from core.analysis.sources import Source, source_id
    from document.analysis.deterministic import extract_documents
    from document.analysis.transactions import MAX_ORDER_DOCUMENTS, check_order_limits

    deadline = monotonic() + ORDER_REPLAY_SECONDS - replays.seconds
    limit = min(MAX_ORDER_DOCUMENTS, settings.PANDECT_ANALYSIS_MAX_SOURCES)
    inputs = run["inputs"]
    provenance = result["provenance"]
    if (
        not 1 <= len(inputs) <= limit
        or len({entry["id"] for entry in inputs}) != len(inputs)
        or run["external_processing"]
        or run["method_version"] != "6"
        or provenance.get("source_inputs") != inputs
        or provenance.get("operation") != run["operation"]
        or provenance.get("method_version") != run["method_version"]
        or provenance.get("external_processing") is not False
    ):
        raise GraphError("Invalid app order extraction history.")
    sources = []
    for entry in inputs:
        pk = record_uuid(entry.get("evidence_id"))
        if (
            entry["kind"] != "document"
            or entry.get("attachment_id")
            or entry.get("result_id")
            or entry.get("geocode_candidate") is not None
            or entry["id"] != source_id({"kind": "document", "id": pk})
        ):
            raise GraphError("Invalid order history citation.")
        original = documents.get(str(pk))
        if original is None:
            continue  # Missing references keep the entire review unavailable.
        if entry["sha256"] != original["sha256"]:
            raise GraphError("The document does not match its citation.")
        sources.append(Source(entry["id"], "document", SimpleNamespace(**original)))

    if len(sources) != len(inputs):
        return

    def read(source):
        if monotonic() >= deadline:
            raise TransferError("order_limit")
        with open_file(source.item.file) as stream:
            content = stream.read(source.item.byte_size + 1)
        if len(content) != source.item.byte_size:
            raise GraphError("The document does not match its citation.")
        if monotonic() >= deadline:
            raise TransferError("order_limit")
        return content, source.item.sha256

    check_order_limits(sources)
    # Selection order affects the layout budget and payment comparisons.
    key = sha256(
        canonical_bytes([run["method_version"], inputs, run["parameters"]])
    ).digest()
    if key not in replays.verified:
        replays.files += len(sources)
        replays.size += sum(source.item.byte_size for source in sources)
        if (
            replays.files > MAX_ORDER_REPLAY_FILES
            or replays.size > MAX_ORDER_REPLAY_BYTES
        ):
            raise TransferError("order_limit")
        expected = extract_documents(sources, read)
        describe_reprocessing_selection(
            expected, SimpleNamespace(parameters=run["parameters"])
        )
        replays.verified[key] = sha256(canonical_bytes(expected)).digest()
    if (
        result["data"]["outcome"] != run["status"]
        or sha256(canonical_bytes(result["data"])).digest() != replays.verified[key]
    ):
        raise GraphError("The app order review does not match the original documents.")


def validate_files(graph, open_file):
    """Validate retained artifacts and order citations after archive byte checks."""
    import base64
    from io import BytesIO

    from PIL import Image, UnidentifiedImageError

    from core.analysis.artifacts import MAX_ARTIFACT_BYTES, decode_artifact
    from document.analysis.transactions import has_order_history

    records = graph["records"]
    artifacts = records.get(ARTIFACT, ())
    runs = records.get("core.analysisrun", ())
    extracts = any(run["operation"] == "native_text" for run in runs)
    if not artifacts and not extracts:
        return
    results = records.get("core.analysisresult", ())
    if not isinstance(records, DiskRecords):
        runs = {row["id"]: row for row in runs}
    if extracts:
        replays = _OrderReplays()
        documents = records.get("document.documentevidence", {})
        if not isinstance(records, DiskRecords):
            documents = {row["id"]: row for row in documents}
        for result in results:
            run = runs.get(result["run_id"])
            if run["operation"] != "native_text":
                continue
            try:
                if has_order_history(result["data"].get("items", ())):
                    started = monotonic()
                    _check_order_report(run, result, documents, open_file, replays)
                    replays.seconds += monotonic() - started
                    if replays.seconds >= ORDER_REPLAY_SECONDS:
                        raise TransferError("order_limit")
            except GraphError, TransferError:
                raise
            except (
                AnalysisError,
                AttributeError,
                KeyError,
                OSError,
                TypeError,
                ValueError,
            ):
                raise GraphError("An app order report could not be verified.") from None

    if not artifacts:
        return
    if not isinstance(records, DiskRecords):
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
